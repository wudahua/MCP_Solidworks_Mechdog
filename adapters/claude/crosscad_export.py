"""SW-04: Layer 0 -> Layer 1 CrossCAD-IR Profile tightening exporter.

Converts SolidWorks Feature Graph IR (Layer 0) into validated CrossCAD-IR Layer 1 exchange IR
(`crosscad-ir/1.0`, `1.1`, `1.2`, `1.3`, or `1.4`) suitable for Creo / CATIA consumption and
`crosscad-package/1`.

Rules enforced:
1. Profile node filtering against `crosscad_ir.profiles.load(profile)` (GAP or optional partial omit).
2. Deterministic node-ID sanitization to `^[a-z][a-z0-9_]{0,27}$` with reference rewriting.
3. Explicit orthonormal `sketch.frame` (from node.frame -> node.ref.frame -> artifact -> ref.plane
   -> canonical datum+offset derivation; else GAP `MISSING_SKETCH_FRAME`).
4. Topology index elimination (`face_index`, `edge_index`, `edge_indices`, `edge_conditions`,
   `select_all_edges`), with optional resolution from `artifact` faces/edges; else GAP
   `TOPOLOGY_INDEX_IN_EXCHANGE`.
5. Fake zero-anchor guard (`near=[0,0,0]` without `origin_anchor_verified=true` -> `FAKE_ZERO_ANCHOR`).
6. Dialect & v1.2.0 canonicalization:
   - `circle.radius` -> `diameter`
   - `helix.reverse` -> `reverse_direction`
   - Layer 0 `box` omitting `ref` -> explicit `ref={"datum":"top"}` (preserves SW +Y!)
   - `surface_cut` (`profile=="1.2"`): SW `flip` -> calibrated `side = "positive" if flip else "negative"`
   - `var_fillet` (`profile=="1.2"`): 2-element `radii` -> `control_points` (ratios 0/1); >2 -> GAP
   - `extrude`: converts SW `canonical_datum` zero-offset flipped frames to `extrude_direction_basis="sketch_frame"`
7. Graph-level declarations (`schema_version`, `units`, `source_cad`, `extrude_direction_basis`,
   `extensions_used`, `extensions_required`) and self-check via `crosscad_ir.validate()`.
"""
from __future__ import annotations

import copy
import math
import re
from typing import Any

_ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,27}$")
_FORBIDDEN_TOPO_KEYS = (
    "face_index",
    "edge_index",
    "edge_indices",
    "edge_conditions",
    "select_all_edges",
    "region_index",
    "region_indices",
    "loop_index",
    "contour_index",
    "segment_index",
    "segment_id",
    "edge_id",
)
_REGION_ANCHOR_LAYER0_KEYS = frozenset({"loops", "owner_feature", "curve_id"})
_STRIP_ROOT_VENDOR_KEYS = (
    "fillet_policy",
    "notes",
    "compensate_flipped_face_normal",
    "use_ir_normal",
    "ignored_sketches",
    "skipped_suppressed_features",
    "skipped_dead_reference_features",
    "_params",
)

_FALLBACK_PROFILES: dict[str, set[str]] = {
    "1.0": {
        "box", "sketch", "extrude", "revolve", "sweep", "loft", "hole", "fillet", "chamfer", "shell",
        "rib", "linear_pattern", "circular_pattern", "curve_pattern", "mirror", "mirror_body",
        "combine", "move_copy_body", "sketch_3d", "helix", "sheet_metal", "sketched_bend",
        "edge_flange", "hem", "surface_extrude", "surface_loft", "surface_planar",
        "knit_surface", "trim_surface", "thicken", "component", "mate",
    },
}
_FALLBACK_PROFILES["1.1"] = _FALLBACK_PROFILES["1.0"] | {
    "surface_revolve", "surface_sweep", "surface_offset", "surface_fill",
}
_FALLBACK_PROFILES["1.2"] = _FALLBACK_PROFILES["1.1"] | {
    "surface_cut", "var_fillet",
}
_FALLBACK_PROFILES["1.3"] = _FALLBACK_PROFILES["1.2"] | {
    "draft",
}
_FALLBACK_PROFILES["1.4"] = _FALLBACK_PROFILES["1.3"] | {
    "cosmetic_thread",
}
_FALLBACK_PROFILES["1.5"] = _FALLBACK_PROFILES["1.4"] | {
    "base_brep",
}

_CANONICAL_FRAMES: dict[str, tuple[list[float], list[float], list[float]]] = {
    # (xdir, ydir, normal_axis)
    "front": ([1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]),
    "top": ([1.0, 0.0, 0.0], [0.0, 0.0, -1.0], [0.0, 1.0, 0.0]),
    "right": ([0.0, 0.0, -1.0], [0.0, 1.0, 0.0], [1.0, 0.0, 0.0]),
}


def _load_allowed_node_types(profile: str) -> set[str]:
    try:
        from crosscad_ir import profiles as cc_profiles
        return set(cc_profiles.load(profile)["by_type"].keys())
    except Exception:
        return set(_FALLBACK_PROFILES.get(profile, _FALLBACK_PROFILES["1.2"]))


def _unit_normal(frame: dict[str, Any] | None) -> list[float] | None:
    if not isinstance(frame, dict):
        return None
    xd, yd = frame.get("xdir"), frame.get("ydir")
    if not (isinstance(xd, list) and len(xd) >= 3 and isinstance(yd, list) and len(yd) >= 3):
        return None
    nx = float(xd[1]) * float(yd[2]) - float(xd[2]) * float(yd[1])
    ny = float(xd[2]) * float(yd[0]) - float(xd[0]) * float(yd[2])
    nz = float(xd[0]) * float(yd[1]) - float(xd[1]) * float(yd[0])
    mag = math.sqrt(nx * nx + ny * ny + nz * nz)
    if mag < 1e-12:
        return None
    return [nx / mag, ny / mag, nz / mag]


def _is_orthonormal(frame: Any, tol: float = 1e-4) -> bool:
    if not isinstance(frame, dict):
        return False
    for k in ("origin", "xdir", "ydir"):
        v = frame.get(k)
        if not (isinstance(v, list) and len(v) == 3 and all(isinstance(x, (int, float)) for x in v)):
            return False
    xd, yd = frame["xdir"], frame["ydir"]
    nx = math.sqrt(sum(float(c) ** 2 for c in xd))
    ny = math.sqrt(sum(float(c) ** 2 for c in yd))
    dot = sum(float(a) * float(b) for a, b in zip(xd, yd))
    return abs(nx - 1.0) <= tol and abs(ny - 1.0) <= tol and abs(dot) <= tol


def _sanitize_node_id(raw: str, used: set[str], fallback_idx: int) -> str:
    if _ID_RE.match(raw) and raw not in used:
        used.add(raw)
        return raw
    s = re.sub(r"[^a-z0-9_]+", "_", str(raw or "").lower()).strip("_")
    if not s:
        s = f"n_{fallback_idx}"
    if not s[0].isalpha():
        s = "n_" + s
    base = s[:28]
    cand = base
    n = 2
    while cand in used or not _ID_RE.match(cand):
        sfx = f"_{n}"
        cand = base[: 28 - len(sfx)] + sfx
        n += 1
    used.add(cand)
    return cand


def _rewrite_refs(node: dict[str, Any], id_map: dict[str, str]) -> None:
    def _mp(val: Any) -> Any:
        if isinstance(val, str):
            return id_map.get(val, val)
        return val

    for k in ("sketch", "path", "surface", "component", "trim_tool", "seed", "main_body"):
        if k in node:
            node[k] = _mp(node[k])
    for k in (
        "features",
        "profiles",
        "guide_curves",
        "target_bodies",
        "tool_bodies",
        "surface_bodies",
        "bodies",
        "boundaries",
        "constraint_curves",
        "split_tools",
    ):
        if isinstance(node.get(k), list):
            node[k] = [_mp(v) if isinstance(v, str) else v for v in node[k]]
    if isinstance(node.get("sides"), list):
        for s in node["sides"]:
            if isinstance(s, dict) and isinstance(s.get("component"), str):
                s["component"] = _mp(s["component"])
    if isinstance(node.get("ref"), dict):
        if isinstance(node["ref"].get("node_face"), dict):
            nf = node["ref"]["node_face"]
            if isinstance(nf.get("node"), str):
                nf["node"] = _mp(nf["node"])
        if isinstance(node["ref"].get("attach"), dict):
            att = node["ref"]["attach"]
            if isinstance(att.get("curve"), str):
                att["curve"] = _mp(att["curve"])


def _extract_artifact_lookups(artifact: dict[str, Any] | None) -> tuple[dict[str, dict[str, Any]], dict[int, dict[str, Any]], dict[int, dict[str, Any]]]:
    sk_frames: dict[str, dict[str, Any]] = {}
    faces_by_i: dict[int, dict[str, Any]] = {}
    edges_by_i: dict[int, dict[str, Any]] = {}
    if not isinstance(artifact, dict):
        return sk_frames, faces_by_i, edges_by_i
    recipe = artifact.get("recipe") or {}
    for sk in recipe.get("sketches") or []:
        if not isinstance(sk, dict):
            continue
        fr = ((sk.get("plane") or {}).get("frame")) or sk.get("frame")
        if _is_orthonormal(fr):
            for key in (sk.get("id"), sk.get("name")):
                if isinstance(key, str) and key:
                    sk_frames[key] = copy.deepcopy(fr)
    for f in recipe.get("faces") or []:
        if isinstance(f, dict) and isinstance(f.get("i"), int):
            faces_by_i[f["i"]] = f
    for e in recipe.get("edges") or []:
        if isinstance(e, dict) and isinstance(e.get("i"), int):
            edges_by_i[e["i"]] = e
    return sk_frames, faces_by_i, edges_by_i


def _face_anchor_from_info(info: dict[str, Any]) -> dict[str, Any] | None:
    pt = info.get("point") or info.get("center")
    if not (isinstance(pt, list) and len(pt) >= 3):
        return None
    anc: dict[str, Any] = {"near": [float(pt[0]), float(pt[1]), float(pt[2])]}
    if isinstance(info.get("kind"), str) and info["kind"]:
        anc["kind"] = info["kind"]
    nm = info.get("normal") or info.get("axis")
    if isinstance(nm, list) and len(nm) >= 3:
        anc["dir"] = [float(nm[0]), float(nm[1]), float(nm[2])]
    if isinstance(info.get("radius"), (int, float)) and float(info["radius"]) > 0:
        anc["radius"] = float(info["radius"])
    return anc


def _edge_anchor_from_info(info: dict[str, Any]) -> dict[str, Any] | None:
    pt = info.get("mid") or info.get("start")
    if not (isinstance(pt, list) and len(pt) >= 3):
        return None
    anc: dict[str, Any] = {"near": [float(pt[0]), float(pt[1]), float(pt[2])]}
    if isinstance(info.get("kind"), str) and info["kind"]:
        anc["kind"] = info["kind"]
    if isinstance(info.get("length"), (int, float)) and float(info["length"]) > 0:
        anc["length"] = float(info["length"])
    if isinstance(info.get("radius"), (int, float)) and float(info["radius"]) > 0:
        anc["radius"] = float(info["radius"])
    return anc


def _clean_fillet_edges_for_export(
    node: dict[str, Any],
    edges_by_i: dict[int, dict[str, Any]],
    warnings: list[str],
) -> None:
    """Filter 180-deg G1 smooth seams & dedup propagate_tangent chains on fillet nodes (Issue #124 #25)."""
    raw_edges = node.get("edges")
    if not isinstance(raw_edges, list) or len(raw_edges) <= 1:
        return
    nid = str(node.get("id") or "")

    def _is_valid_vec3(v: Any) -> bool:
        return (
            isinstance(v, list)
            and len(v) == 3
            and all(isinstance(c, (int, float)) and not isinstance(c, bool) and math.isfinite(float(c)) for c in v)
        )

    def _dist3(a: list[float], b: list[float]) -> float:
        return math.sqrt((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2)

    def _unit3(v: list[float]) -> list[float] | None:
        mag = math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])
        if mag <= 1e-12:
            return None
        return [v[0] / mag, v[1] / mag, v[2] / mag]

    def _cross3(a: list[float], b: list[float]) -> list[float]:
        return [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]

    def _dot3(a: list[float], b: list[float]) -> float:
        return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]

    # 1) Filter explicitly marked 180-deg G1 smooth seams (keep at least 1 edge).
    non_seam: list[Any] = []
    dropped_seams = 0
    for anc in raw_edges:
        if isinstance(anc, dict) and anc.get("anchor_unresolved") is not True:
            dih = anc.get("dihedral_deg")
            is_seam = anc.get("smooth_seam") is True or (
                isinstance(dih, (int, float)) and not isinstance(dih, bool) and float(dih) >= 178.0
            )
            if is_seam:
                dropped_seams += 1
                continue
        non_seam.append(anc)
    if non_seam:
        edges = non_seam
    else:
        edges = list(raw_edges)
        dropped_seams = 0

    # 2) Deduplicate exact/near-duplicate anchors (<= 1e-5 m with matching kind when both present).
    deduped_dup: list[Any] = []
    dropped_dups = 0
    for anc in edges:
        if isinstance(anc, dict) and anc.get("anchor_unresolved") is not True and _is_valid_vec3(anc.get("near")):
            pt = [float(c) for c in anc["near"]]
            ak = str(anc.get("kind") or "").strip().lower()
            is_dup = False
            for kept in deduped_dup:
                if not (isinstance(kept, dict) and kept.get("anchor_unresolved") is not True and _is_valid_vec3(kept.get("near"))):
                    continue
                kk = str(kept.get("kind") or "").strip().lower()
                if ak and kk and ak != kk:
                    continue
                if _dist3(pt, [float(c) for c in kept["near"]]) <= 1e-5:
                    is_dup = True
                    break
            if is_dup:
                dropped_dups += 1
                continue
        deduped_dup.append(anc)
    edges = deduped_dup

    # 3) Union-Find tangent-chain deduplication when propagate_tangent is enabled.
    dropped_chain = 0
    if node.get("propagate_tangent", True) is not False and edges_by_i and len(edges) > 1:
        art_list = [e for e in edges_by_i.values() if isinstance(e, dict)]

        def _edge_geom(anc: Any) -> tuple[list[float], list[float], list[float], list[float]] | None:
            if not (isinstance(anc, dict) and anc.get("anchor_unresolved") is not True and _is_valid_vec3(anc.get("near"))):
                return None
            pt = [float(c) for c in anc["near"]]
            ak = str(anc.get("kind") or "").strip().lower()
            if ak == "circle":
                return None
            best_e = None
            best_d = 2e-4
            for ae in art_list:
                aek = str(ae.get("kind") or "").strip().lower()
                if aek not in ("line", "arc"):
                    continue
                if ak and aek and ak != aek:
                    continue
                ref_pt = ae.get("mid") if _is_valid_vec3(ae.get("mid")) else (ae.get("start") if _is_valid_vec3(ae.get("start")) else None)
                if ref_pt is None:
                    continue
                d = _dist3(pt, [float(c) for c in ref_pt])
                if d <= best_d:
                    best_d = d
                    best_e = ae
            if best_e is None:
                return None
            sp = best_e.get("start")
            ep = best_e.get("end")
            if not (_is_valid_vec3(sp) and _is_valid_vec3(ep)):
                return None
            s = [float(c) for c in sp]
            e = [float(c) for c in ep]
            if _dist3(s, e) <= 1e-9:
                return None
            ek = str(best_e.get("kind") or "").strip().lower()
            if ek == "line":
                u = _unit3([e[0] - s[0], e[1] - s[1], e[2] - s[2]])
                if u is None:
                    return None
                return (s, e, u, u)
            mp = best_e.get("mid")
            if not _is_valid_vec3(mp):
                return None
            m = [float(c) for c in mp]
            a_v = [s[0] - e[0], s[1] - e[1], s[2] - e[2]]
            b_v = [m[0] - e[0], m[1] - e[1], m[2] - e[2]]
            n_c = _cross3(a_v, b_v)
            n_sq = _dot3(n_c, n_c)
            if n_sq <= 1e-24:
                return None
            a_sq = _dot3(a_v, a_v)
            b_sq = _dot3(b_v, b_v)
            num_in = [a_sq * b_v[k] - b_sq * a_v[k] for k in range(3)]
            off = _cross3(num_in, n_c)
            center = [e[k] + off[k] / (2.0 * n_sq) for k in range(3)]
            n_arc = _cross3([m[k] - s[k] for k in range(3)], [e[k] - m[k] for k in range(3)])
            n_arc_u = _unit3(n_arc)
            if n_arc_u is None:
                return None
            ts = _unit3(_cross3(n_arc_u, [s[k] - center[k] for k in range(3)]))
            te = _unit3(_cross3(n_arc_u, [e[k] - center[k] for k in range(3)]))
            if ts is None or te is None:
                return None
            return (s, e, ts, te)

        geoms = [_edge_geom(anc) for anc in edges]
        parent = list(range(len(edges)))

        def _find(x: int) -> int:
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        def _union(x: int, y: int) -> None:
            rx, ry = _find(x), _find(y)
            if rx != ry:
                if rx < ry:
                    parent[ry] = rx
                else:
                    parent[rx] = ry

        ep_tol = 1e-5
        cos_tol = 0.9985
        for i in range(len(edges)):
            gi = geoms[i]
            if gi is None:
                continue
            si, ei, tsi, tei = gi
            for j in range(i + 1, len(edges)):
                gj = geoms[j]
                if gj is None:
                    continue
                sj, ej, tsj, tej = gj
                neg_tsi = [-tsi[0], -tsi[1], -tsi[2]]
                neg_tej = [-tej[0], -tej[1], -tej[2]]
                if (
                    (_dist3(ei, sj) <= ep_tol and _dot3(tei, tsj) >= cos_tol)
                    or (_dist3(ei, ej) <= ep_tol and _dot3(tei, neg_tej) >= cos_tol)
                    or (_dist3(si, sj) <= ep_tol and _dot3(neg_tsi, tsj) >= cos_tol)
                    or (_dist3(si, ej) <= ep_tol and _dot3(neg_tsi, neg_tej) >= cos_tol)
                ):
                    _union(i, j)

        kept_chain: list[Any] = []
        seen_roots: set[int] = set()
        for i, anc in enumerate(edges):
            if geoms[i] is None:
                kept_chain.append(anc)
                continue
            r = _find(i)
            if r in seen_roots:
                dropped_chain += 1
                continue
            seen_roots.add(r)
            kept_chain.append(anc)
        if kept_chain:
            edges = kept_chain

    if dropped_seams or dropped_dups or dropped_chain:
        node["edges"] = edges
        warnings.append(
            f"fillet '{nid}' anchor cleanup: filtered_smooth_seams={dropped_seams}, "
            f"deduped_duplicates={dropped_dups}, deduped_tangent_chains={dropped_chain} "
            f"({len(raw_edges)} -> {len(edges)})."
        )


def _check_zero_anchors(obj: Any, path: str, nid: str, gaps: list[dict[str, Any]]) -> None:
    if isinstance(obj, dict):
        if "near" in obj and isinstance(obj["near"], list) and len(obj["near"]) == 3:
            if all(isinstance(c, (int, float)) for c in obj["near"]):
                norm = math.sqrt(sum(float(c) ** 2 for c in obj["near"]))
                if norm < 1e-12 and obj.get("origin_anchor_verified") is not True:
                    gaps.append({
                        "code": "FAKE_ZERO_ANCHOR",
                        "node_id": nid,
                        "path": path,
                        "message": f"Anchor {path}.near is [0,0,0] without origin_anchor_verified=true.",
                    })
        for k, v in obj.items():
            if k != "frame" and k != "origin":
                _check_zero_anchors(v, f"{path}.{k}", nid, gaps)
    elif isinstance(obj, list):
        for i, item in enumerate(obj):
            _check_zero_anchors(item, f"{path}[{i}]", nid, gaps)


def _check_forbidden_topo(
    obj: Any,
    path: str,
    nid: str,
    gaps: list[dict[str, Any]],
    *,
    in_region_anchors: bool = False,
) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            child_in_ra = in_region_anchors or (k == "region_anchors")
            if k in _FORBIDDEN_TOPO_KEYS:
                gaps.append({
                    "code": "TOPOLOGY_INDEX_IN_EXCHANGE",
                    "node_id": nid,
                    "path": f"{path}.{k}",
                    "message": f"Layer 1 forbids topology selector '{k}'.",
                })
            elif in_region_anchors and k in _REGION_ANCHOR_LAYER0_KEYS:
                gaps.append({
                    "code": "TOPOLOGY_INDEX_IN_EXCHANGE",
                    "node_id": nid,
                    "path": f"{path}.{k}",
                    "message": f"Layer 1 forbids Layer-0 region_anchors key '{k}'.",
                })
            else:
                _check_forbidden_topo(v, f"{path}.{k}", nid, gaps, in_region_anchors=child_in_ra)
    elif isinstance(obj, list):
        for i, item in enumerate(obj):
            _check_forbidden_topo(item, f"{path}[{i}]", nid, gaps, in_region_anchors=in_region_anchors)
    elif in_region_anchors and isinstance(obj, str) and obj.startswith("skseg:"):
        gaps.append({
            "code": "TOPOLOGY_INDEX_IN_EXCHANGE",
            "node_id": nid,
            "path": path,
            "message": f"Layer 1 forbids Layer-0 sketch segment reference '{obj}' in region_anchors.",
        })


def _match_loop_edge_to_profile_prim(
    edge: dict[str, Any],
    profile: list[Any],
    tol: float = 1e-5,
) -> int | None:
    """Match a single region_anchors loop edge to an exact whole primitive in sketch.profile."""
    ekind = str(edge.get("kind") or "").lower()
    if ekind == "line":
        su = edge.get("start_uv")
        eu = edge.get("end_uv")
        if not (
            isinstance(su, list) and len(su) >= 2
            and isinstance(eu, list) and len(eu) >= 2
        ):
            return None
        sx, sy = float(su[0]), float(su[1])
        ex, ey = float(eu[0]), float(eu[1])
        matches: list[int] = []
        for idx, prim in enumerate(profile):
            if not isinstance(prim, dict) or str(prim.get("kind") or "").lower() != "line":
                continue
            try:
                x1, y1 = float(prim["x1"]), float(prim["y1"])
                x2, y2 = float(prim["x2"]), float(prim["y2"])
            except (KeyError, TypeError, ValueError):
                continue
            d1 = math.hypot(sx - x1, sy - y1) + math.hypot(ex - x2, ey - y2)
            d2 = math.hypot(sx - x2, sy - y2) + math.hypot(ex - x1, ey - y1)
            if min(d1, d2) <= tol:
                matches.append(idx)
        return matches[0] if len(matches) == 1 else None
    if ekind == "circle":
        ctr = edge.get("center_uv") or edge.get("center")
        rad = edge.get("radius")
        if rad is None and isinstance(edge.get("diameter"), (int, float)):
            rad = float(edge["diameter"]) / 2.0
        if not (isinstance(ctr, list) and len(ctr) >= 2 and isinstance(rad, (int, float))):
            return None
        cx0, cy0, r0 = float(ctr[0]), float(ctr[1]), float(rad)
        matches = []
        for idx, prim in enumerate(profile):
            if not isinstance(prim, dict) or str(prim.get("kind") or "").lower() != "circle":
                continue
            try:
                pcx, pcy = float(prim["cx"]), float(prim["cy"])
                pd = float(prim["diameter"]) if prim.get("diameter") is not None else float(prim["radius"]) * 2.0
            except (KeyError, TypeError, ValueError):
                continue
            if math.hypot(cx0 - pcx, cy0 - pcy) <= tol and abs(r0 - pd / 2.0) <= tol:
                matches.append(idx)
        return matches[0] if len(matches) == 1 else None
    if ekind in ("arc", "arc_3point"):
        su = edge.get("start_uv")
        eu = edge.get("end_uv")
        ctr = edge.get("center_uv") or edge.get("center")
        rad = edge.get("radius")
        if not (
            isinstance(su, list) and len(su) >= 2
            and isinstance(eu, list) and len(eu) >= 2
        ):
            return None
        sx, sy = float(su[0]), float(su[1])
        ex, ey = float(eu[0]), float(eu[1])
        matches = []
        for idx, prim in enumerate(profile):
            if not isinstance(prim, dict) or str(prim.get("kind") or "").lower() != "arc":
                continue
            try:
                x1, y1 = float(prim["x1"]), float(prim["y1"])
                x2, y2 = float(prim["x2"]), float(prim["y2"])
                pcx, pcy = float(prim["cx"]), float(prim["cy"])
                pr = math.hypot(x1 - pcx, y1 - pcy)
            except (KeyError, TypeError, ValueError):
                continue
            d1 = math.hypot(sx - x1, sy - y1) + math.hypot(ex - x2, ey - y2)
            d2 = math.hypot(sx - x2, sy - y2) + math.hypot(ex - x1, ey - y1)
            if min(d1, d2) > tol:
                continue
            if isinstance(ctr, list) and len(ctr) >= 2:
                if math.hypot(float(ctr[0]) - pcx, float(ctr[1]) - pcy) > tol:
                    continue
            if isinstance(rad, (int, float)) and abs(float(rad) - pr) > tol:
                continue
            matches.append(idx)
        return matches[0] if len(matches) == 1 else None
    return None


def _extract_clean_region_profile_indices(
    region_anchors: list[Any],
    profile: list[Any],
    tol: float = 1e-5,
) -> list[int] | None:
    """Return sorted profile primitive indices when every anchor cleanly maps to closed outer loops."""
    if not region_anchors or not isinstance(profile, list) or not profile:
        return None
    matched_indices: set[int] = set()
    for ra in region_anchors:
        if not isinstance(ra, dict):
            return None
        loops = ra.get("loops")
        if not isinstance(loops, list) or not loops:
            return None
        for lp in loops:
            if not isinstance(lp, dict):
                return None
            if str(lp.get("role") or "").lower() != "outer":
                return None
            edges = lp.get("edges")
            if not isinstance(edges, list) or not edges:
                return None
            if len(edges) == 1:
                if str(edges[0].get("kind") or "").lower() != "circle":
                    return None
                pidx = _match_loop_edge_to_profile_prim(edges[0], profile, tol=tol)
                if pidx is None:
                    return None
                matched_indices.add(pidx)
                continue
            # Check loop closure across edge endpoints
            loop_pts: list[tuple[tuple[float, float], tuple[float, float]]] = []
            for e in edges:
                if not isinstance(e, dict):
                    return None
                su, eu = e.get("start_uv"), e.get("end_uv")
                if not (isinstance(su, list) and len(su) >= 2 and isinstance(eu, list) and len(eu) >= 2):
                    return None
                pidx = _match_loop_edge_to_profile_prim(e, profile, tol=tol)
                if pidx is None:
                    return None
                matched_indices.add(pidx)
                loop_pts.append(((float(su[0]), float(su[1])), (float(eu[0]), float(eu[1]))))
            for i in range(len(loop_pts)):
                p_end = loop_pts[i][1]
                n_start = loop_pts[(i + 1) % len(loop_pts)][0]
                if math.hypot(p_end[0] - n_start[0], p_end[1] - n_start[1]) > tol:
                    # Allow unordered edge orientation: every endpoint must match >= 2 occurrences (degree-2)
                    all_eps = [pt for pair in loop_pts for pt in pair]
                    for ep in all_eps:
                        deg = sum(1 for other in all_eps if math.hypot(ep[0] - other[0], ep[1] - other[1]) <= tol)
                        if deg != 2:
                            return None
                    break
    return sorted(matched_indices) if matched_indices else None


def _split_extrude_region_anchors(
    kept_nodes: list[dict[str, Any]],
    warnings: list[str],
    gaps: list[dict[str, Any]],
    used_ids: set[str],
) -> None:
    """Split deterministically matchable extrude.region_anchors into standalone single-contour sketches."""
    sk_by_id: dict[str, dict[str, Any]] = {
        n["id"]: n for n in kept_nodes if isinstance(n, dict) and n.get("type") == "sketch" and n.get("id")
    }
    consumer_counts: dict[str, int] = {}
    for n in kept_nodes:
        if not isinstance(n, dict):
            continue
        ref_sk = n.get("sketch")
        if isinstance(ref_sk, str) and ref_sk in sk_by_id:
            consumer_counts[ref_sk] = consumer_counts.get(ref_sk, 0) + 1

    # Track which original shared sketch has already been reassigned in-place
    in_place_reused: set[str] = set()
    new_nodes: list[dict[str, Any]] = []
    for node in kept_nodes:
        if not (isinstance(node, dict) and node.get("type") == "extrude" and node.get("region_anchors")):
            new_nodes.append(node)
            continue
        nid = str(node.get("id") or "")
        sk_id = node.get("sketch")
        sk_node = sk_by_id.get(sk_id) if isinstance(sk_id, str) else None
        ras = node.get("region_anchors")
        if sk_node is None or not isinstance(ras, list):
            new_nodes.append(node)
            continue
        profile = sk_node.get("profile")
        if not isinstance(profile, list):
            new_nodes.append(node)
            continue
        matched_idx = _extract_clean_region_profile_indices(ras, profile)
        if matched_idx is None:
            gaps.append({
                "code": "GAP_UNSUPPORTED_SUBMODE",
                "node_id": nid,
                "path": f"nodes.{nid}.region_anchors",
                "message": (
                    f"extrude '{nid}' uses uncalibrated region_anchors on sketch '{sk_id}' that "
                    "cannot be deterministically split into standalone closed outer-contour sketches."
                ),
            })
            new_nodes.append(node)
            continue
        orig_len = len(profile)
        new_profile = [copy.deepcopy(profile[i]) for i in matched_idx]
        if consumer_counts.get(sk_id, 0) == 1 and sk_id not in in_place_reused:
            sk_node["profile"] = new_profile
            node.pop("region_anchors", None)
            in_place_reused.add(sk_id)
            warnings.append(
                f"SPLIT_MULTI_CONTOUR_SKETCH: narrowed sketch '{sk_id}' for extrude '{nid}' "
                f"from {orig_len} to {len(new_profile)} primitive(s) and dropped region_anchors."
            )
            new_nodes.append(node)
        else:
            clone_sk = copy.deepcopy(sk_node)
            clone_id = _sanitize_node_id(f"{nid}_sk", used_ids, len(new_nodes))
            clone_sk["id"] = clone_id
            clone_sk["profile"] = new_profile
            node["sketch"] = clone_id
            node.pop("region_anchors", None)
            warnings.append(
                f"SPLIT_MULTI_CONTOUR_SKETCH: cloned sketch '{sk_id}' -> '{clone_id}' for extrude '{nid}' "
                f"({len(new_profile)}/{orig_len} primitive(s)) and dropped region_anchors."
            )
            new_nodes.append(clone_sk)
            new_nodes.append(node)
    kept_nodes[:] = new_nodes


def _cross3(a: list[float], b: list[float]) -> list[float]:
    return [
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    ]


def _dot3(a: list[float], b: list[float]) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _norm3(v: list[float]) -> list[float] | None:
    mag = math.sqrt(_dot3(v, v))
    if mag < 1e-12:
        return None
    return [v[0] / mag, v[1] / mag, v[2] / mag]


def _local_to_world(frame: dict[str, Any], lx: float, ly: float) -> list[float]:
    o = frame["origin"]
    xd = frame["xdir"]
    yd = frame["ydir"]
    return [
        float(o[0]) + lx * float(xd[0]) + ly * float(yd[0]),
        float(o[1]) + lx * float(xd[1]) + ly * float(yd[1]),
        float(o[2]) + lx * float(xd[2]) + ly * float(yd[2]),
    ]


def _extract_artifact_features(artifact: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(artifact, dict):
        return []
    rec = artifact.get("recipe")
    raw_f = rec.get("features") if isinstance(rec, dict) else None
    flist = raw_f.get("features") if isinstance(raw_f, dict) else raw_f
    if isinstance(flist, list):
        return [f for f in flist if isinstance(f, dict)]
    return []


def _frames_match(fa: dict[str, Any] | None, fb: dict[str, Any] | None, tol: float = 1e-4) -> bool:
    if not (_is_orthonormal(fa) and _is_orthonormal(fb)):
        return False
    for k in ("origin", "xdir", "ydir"):
        va, vb = fa[k], fb[k]
        if any(abs(float(va[i]) - float(vb[i])) > tol for i in range(3)):
            return False
    return True


def _arc_midpoint_and_radius(prim: dict[str, Any]) -> tuple[float, float, float] | None:
    try:
        cx, cy = float(prim["cx"]), float(prim["cy"])
        x1, y1 = float(prim["x1"]), float(prim["y1"])
        x2, y2 = float(prim["x2"]), float(prim["y2"])
        direction = int(prim.get("dir", 1))
    except (KeyError, TypeError, ValueError):
        return None
    r = math.hypot(x1 - cx, y1 - cy)
    if r <= 1e-9:
        return None
    a1 = math.atan2(y1 - cy, x1 - cx)
    a2 = math.atan2(y2 - cy, x2 - cx)
    if direction >= 0:
        span = (a2 - a1) % (2.0 * math.pi)
        if span < 1e-9:
            span = 2.0 * math.pi
        am = a1 + 0.5 * span
    else:
        span = (a1 - a2) % (2.0 * math.pi)
        if span < 1e-9:
            span = 2.0 * math.pi
        am = a1 - 0.5 * span
    return (round(cx + r * math.cos(am), 9), round(cy + r * math.sin(am), 9), r)


def _point_on_ray(px: float, py: float, ox: float, oy: float, tx: float, ty: float, tol: float = 1e-4) -> bool:
    dx, dy = tx - ox, ty - oy
    rlen = math.hypot(dx, dy)
    if rlen < 1e-9:
        return False
    ux, uy = dx / rlen, dy / rlen
    proj = (px - ox) * ux + (py - oy) * uy
    if proj < -tol:
        return False
    perp = abs((px - ox) * uy - (py - oy) * ux)
    return perp <= tol


def _arc_world_point_and_tangent(sk_node: dict[str, Any], at_param: float) -> tuple[list[float], list[float]] | None:
    """Evaluate a 3D world point and unit tangent on a single-arc sketch curve at parameter t in [0, 1]."""
    frame = sk_node.get("frame")
    if not _is_orthonormal(frame):
        return None
    real_prims = [
        p for p in (sk_node.get("profile") or [])
        if isinstance(p, dict) and not p.get("construction")
    ]
    if len(real_prims) != 1:
        return None
    p = real_prims[0]
    kind = p.get("kind")
    if kind == "arc":
        try:
            cx, cy = float(p["cx"]), float(p["cy"])
            x1, y1 = float(p["x1"]), float(p["y1"])
            x2, y2 = float(p["x2"]), float(p["y2"])
            direction = int(p.get("dir", 1))
        except (KeyError, TypeError, ValueError):
            return None
        r = math.hypot(x1 - cx, y1 - cy)
        a1 = math.atan2(y1 - cy, x1 - cx)
        a2 = math.atan2(y2 - cy, x2 - cx)
        if direction >= 0:
            span = (a2 - a1) % (2.0 * math.pi)
            ang = a1 + at_param * span
            tx_l, ty_l = -math.sin(ang), math.cos(ang)
        else:
            span = (a1 - a2) % (2.0 * math.pi)
            ang = a1 - at_param * span
            tx_l, ty_l = math.sin(ang), -math.cos(ang)
        lx, ly = cx + r * math.cos(ang), cy + r * math.sin(ang)
    elif kind == "arc_3point":
        try:
            x1, y1 = float(p["x1"]), float(p["y1"])
            xm, ym = float(p["xm"]), float(p["ym"])
            x2, y2 = float(p["x2"]), float(p["y2"])
        except (KeyError, TypeError, ValueError):
            return None
        d = 2.0 * (x1 * (ym - y2) + xm * (y2 - y1) + x2 * (y1 - ym))
        if abs(d) < 1e-12:
            return None
        cx = ((x1 * x1 + y1 * y1) * (ym - y2) + (xm * xm + ym * ym) * (y2 - y1) + (x2 * x2 + y2 * y2) * (y1 - ym)) / d
        cy = ((x1 * x1 + y1 * y1) * (x2 - xm) + (xm * xm + ym * ym) * (x1 - x2) + (x2 * x2 + y2 * y2) * (xm - x1)) / d
        r = math.hypot(x1 - cx, y1 - cy)
        a1 = math.atan2(y1 - cy, x1 - cx)
        am = math.atan2(ym - cy, xm - cx)
        a2 = math.atan2(y2 - cy, x2 - cx)
        ccw_12 = (a2 - a1) % (2.0 * math.pi)
        ccw_1m = (am - a1) % (2.0 * math.pi)
        if ccw_1m <= ccw_12 + 1e-9:
            ang = a1 + at_param * ccw_12
            tx_l, ty_l = -math.sin(ang), math.cos(ang)
        else:
            cw_12 = (a1 - a2) % (2.0 * math.pi)
            ang = a1 - at_param * cw_12
            tx_l, ty_l = math.sin(ang), -math.cos(ang)
        lx, ly = cx + r * math.cos(ang), cy + r * math.sin(ang)
    else:
        return None
    wpt = _local_to_world(frame, lx, ly)
    xd, yd = frame["xdir"], frame["ydir"]
    wt = _norm3([
        tx_l * float(xd[0]) + ty_l * float(yd[0]),
        tx_l * float(xd[1]) + ty_l * float(yd[1]),
        tx_l * float(xd[2]) + ty_l * float(yd[2]),
    ])
    if wt is None:
        return None
    return wpt, wt


def _recover_v14_sketch_associativity(
    kept_nodes: list[dict[str, Any]],
    artifact: dict[str, Any] | None,
) -> None:
    """Best-effort recovery of Profile 1.4 driving_radius and ref.attach from artifact feature tree."""
    art_feats = _extract_artifact_features(artifact)
    if not art_feats:
        return
    feat_by_name = {f["name"]: f for f in art_feats if isinstance(f.get("name"), str) and f["name"]}
    sk_feats = [f for f in art_feats if f.get("type") in ("ProfileFeature", "BeltProfileFeature") and isinstance(f.get("plane"), dict)]

    # Match IR sketch nodes to artifact ProfileFeatures in order by orthonormal frame equality
    node_to_feat: dict[str, dict[str, Any]] = {}
    feat_name_to_node_id: dict[str, str] = {}
    used_fnames: set[str] = set()
    node_pos: dict[str, int] = {}
    node_by_id: dict[str, dict[str, Any]] = {}
    for pos, node in enumerate(kept_nodes):
        nid = node.get("id", "")
        node_pos[nid] = pos
        node_by_id[nid] = node
        if node.get("type") != "sketch":
            continue
        nf = node.get("frame")
        matched = None
        for sf in sk_feats:
            fn = sf.get("name") or ""
            if fn in used_fnames:
                continue
            pf = (sf.get("plane") or {}).get("frame")
            if _frames_match(nf, pf):
                matched = sf
                break
        if matched is not None:
            fn = matched["name"]
            used_fnames.add(fn)
            node_to_feat[nid] = matched
            feat_name_to_node_id[fn] = nid

    # Pass A: driving_radius recovery (arc + matching radius dimension + optional polar construction rays)
    for node in kept_nodes:
        if node.get("type") != "sketch":
            continue
        nid = node["id"]
        sf = node_to_feat.get(nid)
        if sf is None:
            continue
        profs = node.get("profile")
        if not isinstance(profs, list) or not profs:
            continue
        real_idx = [i for i, p in enumerate(profs) if isinstance(p, dict) and not p.get("construction")]
        cons_idx = [i for i, p in enumerate(profs) if isinstance(p, dict) and p.get("construction")]
        if len(real_idx) != 1 or profs[real_idx[0]].get("kind") != "arc":
            continue
        if len(cons_idx) not in (0, 2):
            continue
        arc_p = profs[real_idx[0]]
        mid_r = _arc_midpoint_and_radius(arc_p)
        if mid_r is None:
            continue
        xm, ym, r_val = mid_r
        dims = sf.get("dimensions") or []
        has_r_dim = any(
            isinstance(d, dict) and isinstance(d.get("value_si"), (int, float))
            and abs(float(d["value_si"]) - r_val) <= 1e-4
            for d in dims
        )
        if not has_r_dim:
            continue
        cx, cy = float(arc_p["cx"]), float(arc_p["cy"])
        x1, y1 = float(arc_p["x1"]), float(arc_p["y1"])
        x2, y2 = float(arc_p["x2"]), float(arc_p["y2"])
        new_arc: dict[str, Any] = {
            "kind": "arc_3point",
            "driving_radius": True,
            "x1": x1,
            "y1": y1,
            "xm": xm,
            "ym": ym,
            "x2": x2,
            "y2": y2,
        }
        has_polar_rays = False
        if len(cons_idx) == 2:
            ray_ok = [False, False]
            for ci in cons_idx:
                cp = profs[ci]
                if cp.get("kind") != "line":
                    ray_ok = [False, False]
                    break
                try:
                    lx1, ly1, lx2, ly2 = float(cp["x1"]), float(cp["y1"]), float(cp["x2"]), float(cp["y2"])
                except (KeyError, TypeError, ValueError):
                    ray_ok = [False, False]
                    break
                if math.hypot(lx1 - cx, ly1 - cy) <= 1e-4:
                    tx, ty = lx2, ly2
                elif math.hypot(lx2 - cx, ly2 - cy) <= 1e-4:
                    tx, ty = lx1, ly1
                else:
                    ray_ok = [False, False]
                    break
                if _point_on_ray(x1, y1, cx, cy, tx, ty):
                    ray_ok[0] = True
                elif _point_on_ray(x2, y2, cx, cy, tx, ty):
                    ray_ok[1] = True
            has_polar_rays = all(ray_ok)
        if has_polar_rays:
            new_arc["lock_center"] = True
            new_arc["lock_angles"] = True
            node["profile"] = [new_arc]
        else:
            node["profile"] = [new_arc] + [profs[ci] for ci in cons_idx]

    # Pass B: ref.attach (curve_normal / point_on_curve) recovery via RefPlane -> RefPoint -> curve sketch
    for node in kept_nodes:
        if node.get("type") != "sketch":
            continue
        nid = node["id"]
        if isinstance(node.get("ref"), dict) and isinstance(node["ref"].get("attach"), dict):
            continue
        sf = node_to_feat.get(nid)
        if sf is None:
            continue
        pl = sf.get("plane") or {}
        if pl.get("support_kind") != "ref_plane":
            continue
        frame = node.get("frame")
        n_sk = _unit_normal(frame)
        if n_sk is None or not _is_orthonormal(frame):
            continue
        support_name = pl.get("support_name")
        start_feats: list[str] = []
        if isinstance(support_name, str) and support_name in feat_by_name:
            start_feats.append(support_name)
        else:
            # Geometric fallback: match user RefPlane with identical origin & normal
            for rf in art_feats:
                if rf.get("type") != "RefPlane" or not isinstance(rf.get("ref_plane"), dict):
                    continue
                rp_info = rf["ref_plane"]
                ro, rn = rp_info.get("origin"), rp_info.get("normal")
                if not (isinstance(ro, list) and len(ro) == 3 and isinstance(rn, list) and len(rn) == 3):
                    continue
                od = math.sqrt(sum((float(frame["origin"][i]) - float(ro[i])) ** 2 for i in range(3)))
                nd = abs(_dot3(n_sk, [float(rn[0]), float(rn[1]), float(rn[2])]))
                if od <= 1e-4 and nd >= 0.999:
                    start_feats.append(rf["name"])
                    break
        if not start_feats:
            continue

        # Bounded BFS (depth <= 4) up RefPlane parents to locate RefPoint on an earlier mapped sketch curve
        queue: list[tuple[str, int]] = [(fn, 0) for fn in start_feats]
        visited: set[str] = set()
        found_attach = None
        while queue and found_attach is None:
            cur_nm, depth = queue.pop(0)
            if cur_nm in visited or depth > 4:
                continue
            visited.add(cur_nm)
            cf = feat_by_name.get(cur_nm)
            if not isinstance(cf, dict):
                continue
            if cf.get("type") == "RefPoint" and isinstance(cf.get("ref_point"), dict):
                rp = cf["ref_point"]
                p_ref = rp.get("point")
                rp_parents = rp.get("parent_features") or []
                curve_id = None
                for pn in rp_parents:
                    cand_id = feat_name_to_node_id.get(pn)
                    if cand_id and node_pos.get(cand_id, 10**9) < node_pos.get(nid, -1):
                        curve_id = cand_id
                        break
                if curve_id and isinstance(p_ref, list) and len(p_ref) == 3:
                    c_node = node_by_id[curve_id]
                    # Check explicit percentage dimension on RefPoint first
                    pct_val = None
                    for d in (cf.get("dimensions") or []):
                        if isinstance(d, dict) and isinstance(d.get("value_si"), (int, float)):
                            dv = float(d["value_si"])
                            if 0.0 <= dv <= 100.0:
                                pct_val = dv
                                break
                    ev_s = _arc_world_point_and_tangent(c_node, 0.0)
                    ev_e = _arc_world_point_and_tangent(c_node, 1.0)
                    at_val: str | float | None = None
                    ev_at = None
                    if pct_val is not None:
                        at_val = round(pct_val / 100.0, 6)
                        ev_at = _arc_world_point_and_tangent(c_node, float(at_val))
                    elif ev_s is not None and math.sqrt(sum((float(p_ref[i]) - ev_s[0][i]) ** 2 for i in range(3))) <= 1e-4:
                        at_val = "start"
                        ev_at = ev_s
                    elif ev_e is not None and math.sqrt(sum((float(p_ref[i]) - ev_e[0][i]) ** 2 for i in range(3))) <= 1e-4:
                        at_val = "end"
                        ev_at = ev_e
                    if at_val is not None and ev_at is not None:
                        wpt, wt = ev_at
                        dot_nt = abs(_dot3(n_sk, wt))
                        diff_o = [float(frame["origin"][i]) - wpt[i] for i in range(3)]
                        dist_o = math.sqrt(_dot3(diff_o, diff_o))
                        if dot_nt >= 0.995 and dist_o <= 1e-4:
                            found_attach = {"kind": "curve_normal", "curve": curve_id, "at": at_val}
                        elif dot_nt <= 0.05:
                            noff = round(_dot3(diff_o, n_sk), 6)
                            att_obj: dict[str, Any] = {"kind": "point_on_curve", "curve": curve_id, "at": at_val}
                            if abs(noff) > 1e-6:
                                att_obj["normal_offset"] = noff
                            found_attach = att_obj
                continue
            rpl_parents = (cf.get("ref_plane") or {}).get("parent_features") or []
            for pn in rpl_parents:
                if pn not in visited:
                    queue.append((pn, depth + 1))

        if found_attach is not None:
            node["ref"] = {"attach": found_attach}


def _audit_sketch_profile_gaps(
    profile: list[Any],
    node_id: str,
    *,
    gap_max_m: float = 1e-4,
    short_seg_max_m: float = 1e-4,
) -> list[str]:
    """Non-mutating scan for micro endpoint gaps and tiny segments inside a sketch profile."""
    if not isinstance(profile, list):
        return []
    pts: list[tuple[int, float, float]] = []
    short_count = 0
    for idx, prim in enumerate(profile):
        if not isinstance(prim, dict):
            continue
        kind = str(prim.get("kind") or "")
        x1, y1, x2, y2 = prim.get("x1"), prim.get("y1"), prim.get("x2"), prim.get("y2")
        if all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (x1, y1, x2, y2)):
            fx1, fy1, fx2, fy2 = float(x1), float(y1), float(x2), float(y2)
            if kind == "line":
                seg_len = math.hypot(fx2 - fx1, fy2 - fy1)
                if 0.0 < seg_len < short_seg_max_m:
                    short_count += 1
            if kind in ("line", "arc"):
                pts.append((idx, fx1, fy1))
                pts.append((idx, fx2, fy2))

    near_count = 0
    min_gap: float | None = None
    for i in range(len(pts)):
        si, xi, yi = pts[i]
        for j in range(i + 1, len(pts)):
            sj, xj, yj = pts[j]
            if si == sj:
                continue
            d = math.hypot(xi - xj, yi - yj)
            if 1e-9 < d < gap_max_m:
                near_count += 1
                if min_gap is None or d < min_gap:
                    min_gap = d

    if near_count == 0 and short_count == 0:
        return []
    min_gap_str = f"{min_gap:.3e}" if min_gap is not None else "n/a"
    return [
        f"SKETCH_MICRO_GAP_OR_SHORT_SEGMENT: sketch '{node_id}' has near_pairs={near_count} "
        f"(min_gap_m={min_gap_str}), short_segments={short_count} (< {short_seg_max_m:.1e} m)"
    ]


def tighten_ir_to_profile(
    graph: dict[str, Any],
    *,
    profile: str = "1.2",
    artifact: dict[str, Any] | None = None,
    allow_partial: bool = False,
    strict_intent: bool = True,
) -> dict[str, Any]:
    """Tighten a SolidWorks Layer 0 Feature Graph IR to a validated CrossCAD-IR Layer 1 graph."""
    if profile not in ("1.0", "1.1", "1.2", "1.3", "1.4", "1.5"):
        raise ValueError(f"Unsupported target CrossCAD-IR profile: {profile!r}")
    if not isinstance(graph, dict) or not isinstance(graph.get("nodes"), list):
        return {
            "ok": False,
            "profile": profile,
            "ir": None,
            "gaps": [{"code": "INVALID_GRAPH", "node_id": "", "message": "graph.nodes must be a list."}],
            "errors": [],
            "warnings": [],
            "omitted_nodes": [],
        }

    allowed = _load_allowed_node_types(profile)
    src = copy.deepcopy(graph)
    input_basis = src.get("extrude_direction_basis")
    sk_frames_art, faces_by_i, edges_by_i = _extract_artifact_lookups(artifact)

    gaps: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    warnings: list[str] = []
    omitted_nodes: list[dict[str, Any]] = []

    # Snapshot original root IDs before in-place ID sanitization
    src_roots = [
        str(n.get("id") or f"n_{idx}")
        for idx, n in enumerate(src["nodes"])
        if isinstance(n, dict) and str(n.get("id") or f"n_{idx}").strip()
    ]

    # 1) Filter nodes by profile & sanitize IDs
    kept_nodes: list[dict[str, Any]] = []
    used_ids: set[str] = set()
    id_map: dict[str, str] = {}
    for idx, node in enumerate(src["nodes"]):
        if not isinstance(node, dict):
            continue
        ntype = str(node.get("type") or "")
        orig_id = str(node.get("id") or f"n_{idx}")
        if ntype not in allowed:
            if allow_partial:
                omitted_nodes.append({"id": orig_id, "type": ntype, "reason": "GAP_UNSUPPORTED_NODE_V1"})
                warnings.append(f"omitted unsupported node '{orig_id}' ({ntype}) under profile {profile}")
                continue
            gaps.append({
                "code": "GAP_UNSUPPORTED_NODE_V1",
                "node_id": orig_id,
                "type": ntype,
                "message": f"Node type '{ntype}' is outside CrossCAD-IR profile {profile}.",
            })
            continue
        new_id = _sanitize_node_id(orig_id, used_ids, idx)
        id_map[orig_id] = new_id
        node["id"] = new_id
        kept_nodes.append(node)

    # Rewrite references across kept nodes & track sketch frames / datums for extrude conversion
    sketch_info: dict[str, tuple[dict[str, Any] | None, str | None, float]] = {}
    for node in kept_nodes:
        _rewrite_refs(node, id_map)
        nid = node["id"]
        ntype = node["type"]

        # 2) Ensure explicit sketch frame
        if ntype == "sketch":
            ref = node.get("ref") if isinstance(node.get("ref"), dict) else {}
            datum = ref.get("datum")
            offset = float(ref.get("offset") or 0.0)
            frame = node.get("frame")
            if not _is_orthonormal(frame) and isinstance(ref.get("frame"), dict) and _is_orthonormal(ref["frame"]):
                frame = copy.deepcopy(ref["frame"])
            if not _is_orthonormal(frame) and nid in sk_frames_art:
                frame = copy.deepcopy(sk_frames_art[nid])
            if not _is_orthonormal(frame) and isinstance(ref.get("plane"), dict) and _is_orthonormal(ref["plane"]):
                frame = copy.deepcopy(ref["plane"])
            if not _is_orthonormal(frame) and isinstance(datum, str) and datum in _CANONICAL_FRAMES:
                xd, yd, nm = _CANONICAL_FRAMES[datum]
                frame = {
                    "origin": [nm[0] * offset, nm[1] * offset, nm[2] * offset],
                    "xdir": list(xd),
                    "ydir": list(yd),
                }
            if _is_orthonormal(frame):
                node["frame"] = frame
            else:
                gaps.append({
                    "code": "MISSING_SKETCH_FRAME",
                    "node_id": nid,
                    "message": f"Sketch '{nid}' has no explicit or derivable orthonormal frame.",
                })
            sketch_info[nid] = (frame if _is_orthonormal(frame) else None, datum, offset)

            # Non-mutating micro-gap / short-segment diagnostic on source sketch coordinates
            if isinstance(node.get("profile"), list):
                warnings.extend(_audit_sketch_profile_gaps(node["profile"], nid))

            # 5a) Circle radius -> diameter; closed spline fallback (profile 1.4)
            if isinstance(node.get("profile"), list):
                for prim in node["profile"]:
                    if isinstance(prim, dict) and prim.get("kind") == "circle":
                        if prim.get("diameter") is None and isinstance(prim.get("radius"), (int, float)):
                            prim["diameter"] = float(prim["radius"]) * 2.0
                        prim.pop("radius", None)
                    elif (
                        profile == "1.4"
                        and isinstance(prim, dict)
                        and prim.get("kind") == "spline"
                        and prim.get("closed") is None
                        and isinstance(prim.get("points"), list)
                        and len(prim["points"]) >= 8
                        and len(prim["points"]) % 2 == 0
                    ):
                        pts = prim["points"]
                        if math.hypot(float(pts[-2]) - float(pts[0]), float(pts[-1]) - float(pts[1])) < 1e-6:
                            prim["points"] = pts[:-2]
                            prim["closed"] = True

        # 5b) Helix reverse -> reverse_direction
        elif ntype == "helix":
            if "reverse" in node and "reverse_direction" not in node:
                node["reverse_direction"] = bool(node["reverse"])

        # 5b2) revolve: always emit explicit operation (Profile 1.3 PR #49 errata); guard revolve_type (P4 / v1.4.5)
        elif ntype == "revolve":
            if "operation" not in node or node.get("operation") is None:
                node["operation"] = "boss"
            if "revolve_type" in node:
                rt = str(node.get("revolve_type") or "").strip().lower()
                if rt in ("", "one_direction", "blind"):
                    node.pop("revolve_type", None)
                    warnings.append(f"stripped redundant revolve.revolve_type='{rt or 'one_direction'}' on '{nid}'.")
                else:
                    gaps.append({
                        "code": "GAP_UNSUPPORTED_SUBMODE",
                        "node_id": nid,
                        "path": f"nodes.{nid}.revolve_type",
                        "message": f"Profile {profile} does not declare revolve.revolve_type='{rt}'.",
                    })

        # 5b3) sweep / surface_sweep: fail closed on twisted sweep instead of silently dropping twist (P3 / v1.4.5)
        elif ntype in ("sweep", "surface_sweep"):
            _trivial_twist_modes = ("", "follow_path", "constant_normal", "keep_normal_constant", "none")
            has_nontrivial_mode = False
            bad_mode_key = "twist_ctrl"
            for mkey in ("twist_ctrl", "twist_control_type", "orientation"):
                if mkey in node and node.get(mkey) is not None:
                    mval = str(node.get(mkey) or "").strip().lower()
                    if mval not in _trivial_twist_modes:
                        has_nontrivial_mode = True
                        bad_mode_key = mkey
                        break
            has_non_zero_twist = False
            bad_angle_key = "twist_angle"
            for tk in ("twist_angle", "twist_angle_deg", "twist_turns"):
                tv = node.get(tk)
                if isinstance(tv, (int, float)) and not isinstance(tv, bool) and abs(float(tv)) > 1e-12:
                    has_non_zero_twist = True
                    bad_angle_key = tk
                    break
            if has_nontrivial_mode or has_non_zero_twist:
                gaps.append({
                    "code": "GAP_UNSUPPORTED_SUBMODE",
                    "node_id": nid,
                    "path": f"nodes.{nid}.{bad_angle_key if has_non_zero_twist else bad_mode_key}",
                    "message": (
                        f"Profile {profile} does not calibrate twisted {ntype} "
                        "(twist_ctrl/twist_angle/orientation); fail closed instead of dropping twist semantics."
                    ),
                })

        # 5b4) pattern submode / vendor field hygiene (P4 / v1.4.5)
        elif ntype == "curve_pattern":
            for gk in ("tangent_to_curve", "align_to_curve", "offset_curve", "flip"):
                if gk in node:
                    gv = node.get(gk)
                    if gv is False or gv is None:
                        node.pop(gk, None)
                        warnings.append(f"stripped default curve_pattern.{gk}={gv!r} on '{nid}'.")
                    else:
                        gaps.append({
                            "code": "GAP_UNSUPPORTED_SUBMODE",
                            "node_id": nid,
                            "path": f"nodes.{nid}.{gk}",
                            "message": (
                                f"Profile {profile} does not declare curve_pattern.{gk}=true; "
                                "fail closed instead of silently dropping geometric pattern semantics."
                            ),
                        })
            if "geometry_pattern" in node:
                gp = node.pop("geometry_pattern")
                if gp is True:
                    node.setdefault("extensions", {}).setdefault("solidworks", {})["geometry_pattern"] = True
                    warnings.append(f"moved curve_pattern.geometry_pattern=true to extensions.solidworks on '{nid}'.")
                else:
                    warnings.append(f"stripped default curve_pattern.geometry_pattern={gp!r} on '{nid}'.")

        elif ntype in ("circular_pattern", "linear_pattern"):
            if "geometry_pattern" in node:
                gp = node.pop("geometry_pattern")
                if gp is True:
                    node.setdefault("extensions", {}).setdefault("solidworks", {})["geometry_pattern"] = True
                    warnings.append(f"moved {ntype}.geometry_pattern=true to extensions.solidworks on '{nid}'.")
                else:
                    warnings.append(f"stripped default {ntype}.geometry_pattern={gp!r} on '{nid}'.")
            if ntype == "linear_pattern" and "flip" in node:
                fv = node.get("flip")
                if fv is False or fv is None:
                    node.pop("flip", None)
                    warnings.append(f"stripped default linear_pattern.flip={fv!r} on '{nid}'.")
                else:
                    dv = node.get("direction")
                    if (
                        isinstance(dv, list)
                        and len(dv) == 3
                        and all(isinstance(c, (int, float)) and not isinstance(c, bool) for c in dv)
                    ):
                        node["direction"] = [-float(c) for c in dv]
                        node.pop("flip", None)
                        warnings.append(f"folded linear_pattern.flip=true into negated direction on '{nid}'.")
                    else:
                        gaps.append({
                            "code": "GAP_UNSUPPORTED_SUBMODE",
                            "node_id": nid,
                            "path": f"nodes.{nid}.flip",
                            "message": f"Profile {profile} cannot fold linear_pattern.flip=true for direction={dv!r}.",
                        })

        # 5c) Preserve SW Layer 0 box default (+Y top) explicitly so Layer 1 default (+Z front) never rotates it
        elif ntype == "box":
            ref = node.get("ref")
            if ref is None:
                node["ref"] = {"datum": "top"}
            elif isinstance(ref, dict) and ref.get("datum") is None and ref.get("face") is None and ref.get("plane") is None:
                ref["datum"] = "top"

        # 5d) surface_cut (v1.2/v1.3/v1.4): SW flip -> calibrated side ('positive'|'negative')
        elif ntype == "surface_cut" and profile in ("1.2", "1.3", "1.4"):
            if node.get("side") is None:
                node["side"] = "positive" if bool(node.get("flip", False)) else "negative"
            node.pop("flip", None)
            node.pop("flip_side", None)

        # 5e) var_fillet (v1.2/v1.3/v1.4 Option A): 2-element radii -> control_points; >2 -> GAP
        elif ntype == "var_fillet" and profile in ("1.2", "1.3", "1.4"):
            if isinstance(node.get("radii"), list):
                radii = node["radii"]
                if len(radii) == 2 and all(isinstance(r, (int, float)) and float(r) > 0 for r in radii):
                    node["control_points"] = [
                        {"radius": float(radii[0]), "ratio": 0.0},
                        {"radius": float(radii[1]), "ratio": 1.0},
                    ]
                    node.pop("radii", None)
                else:
                    gaps.append({
                        "code": "GAP_VAR_FILLET_MULTI_RADII_NO_RATIOS",
                        "node_id": nid,
                        "message": "var_fillet with >2 radii lacks explicit control_point ratios for Layer 1 v1.2.",
                    })

        # 5e2) surface_revolve (v1.3/v1.4 PR #49 errata): require explicit non-degenerate 2D axis
        elif ntype == "surface_revolve" and profile in ("1.3", "1.4", "1.5"):
            ax = node.get("axis")
            ax_ok = (
                isinstance(ax, dict)
                and all(
                    isinstance(ax.get(k), (int, float))
                    and not isinstance(ax.get(k), bool)
                    and math.isfinite(float(ax[k]))
                    for k in ("x1", "y1", "x2", "y2")
                )
                and math.hypot(float(ax["x2"]) - float(ax["x1"]), float(ax["y2"]) - float(ax["y1"])) > 1e-12
            )
            if not ax_ok:
                gaps.append({
                    "code": "CROSSCAD_PROFILE_INVALID",
                    "node_id": nid,
                    "message": f"Profile {profile} surface_revolve requires explicit non-degenerate 2D axis {{x1, y1, x2, y2}}.",
                })

        # 5e3) surface_offset: canonical 'reversed' boolean (migrate non-conflicting legacy 'reverse');
        # v1.3/v1.4 must be open sheet body (closed=false)
        elif ntype == "surface_offset":
            if "reverse" in node:
                rev_alias = node.get("reverse")
                if not isinstance(rev_alias, bool):
                    gaps.append({
                        "code": "CROSSCAD_PROFILE_INVALID",
                        "node_id": nid,
                        "message": f"surface_offset.reverse must be a boolean (got {rev_alias!r}).",
                    })
                elif (
                    "reversed" in node
                    and isinstance(node.get("reversed"), bool)
                    and node["reversed"] != rev_alias
                ):
                    gaps.append({
                        "code": "CROSSCAD_PROFILE_INVALID",
                        "node_id": nid,
                        "message": (
                            f"Conflicting surface_offset direction keys: "
                            f"reversed={node['reversed']!r} vs reverse={rev_alias!r}."
                        ),
                    })
                else:
                    node["reversed"] = bool(node.pop("reverse"))
            node["reversed"] = bool(node.get("reversed", False))
            if profile in ("1.3", "1.4", "1.5"):
                if node.get("closed") is True:
                    gaps.append({
                        "code": "CROSSCAD_PROFILE_INVALID",
                        "node_id": nid,
                        "message": f"Profile {profile} surface_offset requires open sheet body (closed=false).",
                    })
                else:
                    node.setdefault("closed", False)

        # 5e3a) thicken: always export explicit side (SW default 'side1') to prevent cross-CAD divergence
        elif ntype == "thicken":
            side = node.get("side")
            if side is None:
                node["side"] = "side1"
            elif side not in ("side1", "side2", "both"):
                gaps.append({
                    "code": "CROSSCAD_PROFILE_INVALID",
                    "node_id": nid,
                    "message": f"thicken.side must be one of ['side1', 'side2', 'both'] (got {side!r}).",
                })

        # 5e3a2) loft / surface_loft / surface_fill: fail closed on uncalibrated cross-CAD G1/G2 continuity
        elif ntype in ("loft", "surface_loft", "surface_fill"):
            _cont_keys = (
                "continuity",
                "start_continuity",
                "end_continuity",
                "boundary_continuity",
                "tangency",
                "start_tangency",
                "end_tangency",
            )
            _trivial_cont = {"", "none", "free", "g0", "position"}

            def _has_uncal_cont(val: Any) -> bool:
                if val is None or val is False:
                    return False
                if val is True:
                    return True
                if isinstance(val, str):
                    return val.strip().lower() not in _trivial_cont
                if isinstance(val, list):
                    return any(_has_uncal_cont(x) for x in val)
                if isinstance(val, dict):
                    return any(_has_uncal_cont(v) for v in val.values())
                return True

            for ckey in _cont_keys:
                if ckey in node and _has_uncal_cont(node[ckey]):
                    gaps.append({
                        "code": "GAP_EXT_PRECONDITION_FAILED",
                        "node_id": nid,
                        "message": (
                            f"Profile {profile} has not calibrated cross-CAD G1/G2 continuity "
                            f"on '{ntype}.{ckey}' ({node[ckey]!r}); fail closed instead of downgrading."
                        ),
                    })

        # 5e3b) draft Layer 0 -> Layer 1 (v1.3 / v1.4 RFC-001 canonical fields)
        elif ntype == "draft" and profile in ("1.3", "1.4", "1.5"):
            if "neutral_plane" not in node and isinstance(node.get("plane"), str):
                p_low = node["plane"].strip().lower()
                d_map = {"front plane": "front", "top plane": "top", "right plane": "right", "front": "front", "top": "top", "right": "right"}
                datum_d = d_map.get(p_low)
                if datum_d is not None:
                    node["neutral_plane"] = {"datum": datum_d}
                    if "pull_direction" not in node:
                        nb = _CANONICAL_FRAMES[datum_d][2]
                        sign = -1.0 if bool(node.get("reverse")) else 1.0
                        node["pull_direction"] = [sign * nb[0], sign * nb[1], sign * nb[2]]
                    node.pop("plane", None)
                    node.pop("reverse", None)
            if "angle" not in node and isinstance(node.get("angle_deg"), (int, float)):
                node["angle"] = round(math.radians(float(node["angle_deg"])), 12)
                node.pop("angle_deg", None)
            if isinstance(node.get("faces"), list):
                norm_faces = []
                for fc in node["faces"]:
                    if isinstance(fc, dict):
                        f_out: dict[str, Any] = {"kind": str(fc.get("kind") or "plane")}
                        if isinstance(fc.get("near"), list) and len(fc["near"]) == 3:
                            f_out["near"] = [float(v) for v in fc["near"]]
                        elif isinstance(fc.get("point"), list) and len(fc["point"]) == 3:
                            f_out["near"] = [float(v) for v in fc["point"]]
                        if isinstance(fc.get("dir"), list) and len(fc["dir"]) == 3:
                            f_out["dir"] = [float(v) for v in fc["dir"]]
                        elif isinstance(fc.get("normal"), list) and len(fc["normal"]) == 3:
                            f_out["dir"] = [float(v) for v in fc["normal"]]
                        norm_faces.append(f_out)
                if norm_faces:
                    node["faces"] = norm_faces

        # 5e4) cosmetic_thread & hole (v1.4 RFC-003 invariants)
        elif ntype == "component":
            if "config" in node:
                node.pop("config", None)
                warnings.append(f"stripped SW Layer-0 component.config on '{nid}' for Layer 1 export.")
            tf = node.get("transform")
            if isinstance(tf, list) and len(tf) == 12:
                if all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in tf):
                    node["transform"] = [float(v) for v in tf] + [1.0]

        elif ntype == "cosmetic_thread" and profile in ("1.4", "1.5"):
            if isinstance(node.get("start_face_index"), int) and "start_face" not in node and faces_by_i:
                sfinfo = faces_by_i.get(node["start_face_index"])
                sanc = _face_anchor_from_info(sfinfo) if sfinfo else None
                if sanc is not None:
                    node["start_face"] = sanc
                    node.pop("start_face_index", None)
            has_through = bool(node.get("through"))
            has_depth = node.get("depth") is not None
            if has_through == has_depth:
                gaps.append({
                    "code": "CROSSCAD_PROFILE_INVALID",
                    "node_id": nid,
                    "message": "Profile 1.4 cosmetic_thread requires exactly one of through=true or depth.",
                })
            elif has_depth and not isinstance(node.get("start_face"), dict):
                gaps.append({
                    "code": "CROSSCAD_PROFILE_INVALID",
                    "node_id": nid,
                    "message": "Profile 1.4 blind cosmetic_thread requires explicit start_face anchor.",
                })

        elif ntype == "hole" and profile in ("1.4", "1.5"):
            has_pt = node.get("point") is not None
            has_pts = node.get("points") is not None
            if has_pt and has_pts:
                gaps.append({
                    "code": "CROSSCAD_PROFILE_INVALID",
                    "node_id": nid,
                    "message": "Profile 1.4 hole forbids specifying both 'point' and 'points'.",
                })
            elif has_pts:
                pts = node.get("points")
                pts_ok = (
                    isinstance(pts, list)
                    and len(pts) > 0
                    and all(
                        isinstance(p, list)
                        and len(p) == 3
                        and all(
                            isinstance(c, (int, float))
                            and not isinstance(c, bool)
                            and math.isfinite(float(c))
                            for c in p
                        )
                        for p in pts
                    )
                )
                if not pts_ok:
                    gaps.append({
                        "code": "CROSSCAD_PROFILE_INVALID",
                        "node_id": nid,
                        "message": "Profile 1.4 hole.points must be a non-empty list of finite [x, y, z] coordinates.",
                    })

        # 5f) extrude: fail-closed uncalibrated submodes & convert canonical_datum flipped frames -> sketch_frame
        elif ntype == "extrude":
            if node.get("flip_side_to_cut") is True and profile != "1.5":
                gaps.append({
                    "code": "GAP_UNSUPPORTED_SUBMODE",
                    "node_id": nid,
                    "path": f"nodes.{nid}.flip_side_to_cut",
                    "message": "extrude.flip_side_to_cut=true is not yet calibrated across Layer 1 CAD kernels.",
                })
            draft_ang = node.get("draft_angle")
            if (
                isinstance(draft_ang, (int, float))
                and not isinstance(draft_ang, bool)
                and abs(float(draft_ang)) > 1e-12
                and not isinstance(node.get("draft_outward"), bool)
            ):
                gaps.append({
                    "code": "GAP_EXT_PRECONDITION_FAILED",
                    "node_id": nid,
                    "path": f"nodes.{nid}.draft_angle",
                    "message": "extrude.draft_angle requires explicit boolean draft_outward in Layer 1.",
                })
            if input_basis != "sketch_frame" and node.get("end", "blind") not in ("mid_plane", "through_all_both"):
                sk_id = node.get("sketch")
                sinfo = sketch_info.get(sk_id) if isinstance(sk_id, str) else None
                if sinfo is not None:
                    s_frame, s_datum, s_off = sinfo
                    if (
                        s_frame is not None
                        and s_datum in _CANONICAL_FRAMES
                        and (abs(s_off) <= 1e-9 or src.get("auto_generated") is True)
                    ):
                        n_fr = _unit_normal(s_frame)
                        n_can = _CANONICAL_FRAMES[s_datum][2]
                        if n_fr is not None:
                            dot = n_fr[0] * n_can[0] + n_fr[1] * n_can[1] + n_fr[2] * n_can[2]
                            if dot < -0.9:
                                node["reversed"] = not bool(node.get("reversed", False))

        # 3) Convert topology indices when artifact lookup data is available
        if isinstance(node.get("edge_indices"), list) and "edges" not in node and edges_by_i:
            converted_edges = []
            ok_all = True
            for ei in node["edge_indices"]:
                anc = _edge_anchor_from_info(edges_by_i[ei]) if isinstance(ei, int) and ei in edges_by_i else None
                if anc is None:
                    ok_all = False
                    break
                converted_edges.append(anc)
            if ok_all and converted_edges:
                node["edges"] = converted_edges
                node.pop("edge_indices", None)
        if isinstance(node.get("face_index"), int) and "face" not in node and faces_by_i:
            finfo = faces_by_i.get(node["face_index"])
            anc = _face_anchor_from_info(finfo) if finfo else None
            if anc is not None:
                node["face"] = anc
                node.pop("face_index", None)
        if isinstance(node.get("ref"), dict) and isinstance(node["ref"].get("face"), dict):
            rf = node["ref"]["face"]
            if isinstance(rf.get("face_index"), int) and faces_by_i:
                finfo = faces_by_i.get(rf["face_index"])
                anc = _face_anchor_from_info(finfo) if finfo else None
                if anc is not None:
                    node["ref"]["face"] = anc

        # Filter 180-deg G1 smooth seams & dedup propagate_tangent chains on fillet nodes;
        # relocate SW-specific keep_features on fillet/chamfer into declared extensions.solidworks.
        if ntype in ("fillet", "chamfer") and "keep_features" in node:
            kf_val = node.pop("keep_features")
            node.setdefault("extensions", {}).setdefault("solidworks", {})["keep_features"] = kf_val
            warnings.append(f"relocated SW-specific '{ntype}.keep_features' into extensions.solidworks on node '{nid}'.")
        if ntype == "fillet":
            _clean_fillet_edges_for_export(node, edges_by_i, warnings)

        # Zero anchors checked immediately; forbidden topo checked after deterministic multi-contour split
        _check_zero_anchors(node, f"nodes.{nid}", nid, gaps)

    # 5f2) Deterministic multi-contour shared sketch splitting for extrude.region_anchors
    _split_extrude_region_anchors(kept_nodes, warnings, gaps, used_ids)

    # Remaining forbidden topology keys (incl. Layer-0 region_anchors keys & skseg:*) -> GAP
    for node in kept_nodes:
        nid = str(node.get("id") or "")
        _check_forbidden_topo(node, f"nodes.{nid}", nid, gaps)

    # 5g) Profile 1.4 best-effort associativity recovery (driving_radius & sketch.ref.attach)
    if profile in ("1.4", "1.5") and artifact is not None:
        _recover_v14_sketch_associativity(kept_nodes, artifact)

    # 6) Graph-level declarations (strip known harmless SW Layer-0 root vendor metadata)
    out_graph: dict[str, Any] = {}
    for k, v in src.items():
        if k in _STRIP_ROOT_VENDOR_KEYS:
            warnings.append(f"stripped SW Layer-0 root vendor field '{k}' for Layer 1 export.")
            continue
        if k not in ("nodes", "schema_version", "units", "source_cad", "extrude_direction_basis",
                     "extensions_used", "extensions_required", "document_type"):
            out_graph[k] = v
    out_graph["schema_version"] = f"crosscad-ir/{profile}"
    if profile in ("1.4", "1.5"):
        out_graph["profile_version"] = "1.4.0"
    out_graph["units"] = "meters"
    out_graph["source_cad"] = "solidworks"
    out_graph["extrude_direction_basis"] = "sketch_frame"
    out_graph["document_type"] = src.get("document_type") or (
        "assembly" if any(n.get("type") in ("component", "mate") for n in kept_nodes) else "part"
    )
    if omitted_nodes:
        exts = out_graph.setdefault("extensions", {})
        sw_ext = exts.setdefault("solidworks", {})
        sw_ext["omitted_features"] = omitted_nodes
    out_graph["nodes"] = kept_nodes

    # Collect declared extension namespaces across graph & nodes
    used_ns: set[str] = set()
    if isinstance(out_graph.get("extensions"), dict):
        used_ns.update(k for k in out_graph["extensions"].keys() if isinstance(k, str) and k)
    for node in kept_nodes:
        if isinstance(node.get("extensions"), dict):
            used_ns.update(k for k in node["extensions"].keys() if isinstance(k, str) and k)
    if used_ns or profile in ("1.2", "1.3", "1.4"):
        out_graph["extensions_used"] = sorted(used_ns)
        out_graph["extensions_required"] = []

    if gaps:
        return {
            "ok": False,
            "profile": profile,
            "ir": None,
            "gaps": gaps,
            "errors": errors,
            "warnings": warnings,
            "omitted_nodes": omitted_nodes,
        }

    # 7) Self-check via crosscad_ir.verify_export() (v1.4.4+) or validate() fallback
    export_verify_report: dict[str, Any] | None = None
    rev_id_map = {new_id: orig_id for orig_id, new_id in id_map.items()}
    exp_roots = [rev_id_map.get(n["id"], n["id"]) for n in kept_nodes if n["id"] in rev_id_map]
    acc_gap_roots = [str(o.get("id") or "") for o in omitted_nodes if str(o.get("id") or "").strip()]
    source_summary = {
        "source_roots": src_roots,
        "exported_roots": exp_roots,
        "accounted_gap_roots": acc_gap_roots,
    }

    def _validate_local_v13() -> dict[str, Any] | None:
        import os
        import sys

        _comp_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "compiler", "solidworks"))
        if _comp_dir not in sys.path:
            sys.path.insert(0, _comp_dir)
        from pycompiler import ir_schema as _ir_schema

        errs = _ir_schema.validate(out_graph)
        if errs:
            return {
                "ok": False,
                "profile": profile,
                "ir": None,
                "gaps": [],
                "errors": [{"message": e} for e in errs],
                "warnings": warnings,
                "omitted_nodes": omitted_nodes,
            }
        warnings.append(f"installed crosscad_ir lacks profile {profile}; validated with local ir_schema.")
        return None

    try:
        import crosscad_ir
        if hasattr(crosscad_ir, "verify_export"):
            try:
                vrep = crosscad_ir.verify_export(
                    out_graph,
                    profile=profile,
                    source_summary=source_summary,
                    strict_intent=strict_intent,
                    strict_fields=True,
                )
            except (FileNotFoundError, KeyError, ValueError):
                if profile not in ("1.3", "1.4"):
                    raise
                local_fail = _validate_local_v13()
                if local_fail is not None:
                    return local_fail
            else:
                export_verify_report = vrep
                if not vrep.get("ok"):
                    val_dict = vrep.get("validation") or {}
                    val_errs = list(val_dict.get("errors") or [])
                    val_gaps = list(val_dict.get("gaps") or [])
                    only_unsupported_sv = (
                        profile in ("1.3", "1.4")
                        and bool(val_errs)
                        and all(
                            (e.get("code") if isinstance(e, dict) else getattr(e, "code", None))
                            == "UNSUPPORTED_SCHEMA_VERSION"
                            for e in val_errs
                        )
                    )
                    if only_unsupported_sv:
                        local_fail = _validate_local_v13()
                        if local_fail is not None:
                            return local_fail
                    else:
                        return {
                            "ok": False,
                            "profile": profile,
                            "ir": None,
                            "gaps": val_gaps,
                            "errors": val_errs or [
                                {"code": vrep.get("code"), "message": e}
                                for e in (vrep.get("errors") or [])
                            ],
                            "warnings": warnings + [
                                w.get("message", str(w)) if isinstance(w, dict) else str(w)
                                for w in (vrep.get("warnings") or [])
                            ],
                            "omitted_nodes": omitted_nodes,
                            "export_verify": vrep,
                        }
                else:
                    warnings.extend(
                        w.get("message", str(w)) if isinstance(w, dict) else str(w)
                        for w in (vrep.get("warnings") or [])
                    )
        else:
            try:
                rep = crosscad_ir.validate(out_graph, profile=profile)
            except (FileNotFoundError, KeyError, ValueError):
                if profile not in ("1.3", "1.4"):
                    raise
                local_fail = _validate_local_v13()
                if local_fail is not None:
                    return local_fail
            else:
                if not rep.ok:
                    only_unsupported_sv = (
                        profile in ("1.3", "1.4")
                        and bool(rep.errors)
                        and all(
                            (e.get("code") if isinstance(e, dict) else getattr(e, "code", None))
                            == "UNSUPPORTED_SCHEMA_VERSION"
                            for e in rep.errors
                        )
                    )
                    if only_unsupported_sv:
                        local_fail = _validate_local_v13()
                        if local_fail is not None:
                            return local_fail
                    else:
                        return {
                            "ok": False,
                            "profile": profile,
                            "ir": None,
                            "gaps": list(rep.gaps),
                            "errors": list(rep.errors),
                            "warnings": warnings + [w.get("message", str(w)) if isinstance(w, dict) else str(w) for w in rep.warnings],
                            "omitted_nodes": omitted_nodes,
                        }
                else:
                    warnings.extend(w.get("message", str(w)) if isinstance(w, dict) else str(w) for w in rep.warnings)
    except ImportError:
        warnings.append("crosscad_ir package not installed; skipped Layer 1 self-check.")

    res: dict[str, Any] = {
        "ok": True,
        "profile": profile,
        "ir": out_graph,
        "gaps": [],
        "errors": [],
        "warnings": warnings,
        "omitted_nodes": omitted_nodes,
        "partial": bool(omitted_nodes),
    }
    if export_verify_report is not None:
        res["export_verify"] = export_verify_report
    return res
