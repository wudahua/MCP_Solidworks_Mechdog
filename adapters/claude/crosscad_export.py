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
_FORBIDDEN_TOPO_KEYS = ("face_index", "edge_index", "edge_indices", "edge_conditions", "select_all_edges")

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


def _check_forbidden_topo(obj: Any, path: str, nid: str, gaps: list[dict[str, Any]]) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in _FORBIDDEN_TOPO_KEYS:
                gaps.append({
                    "code": "TOPOLOGY_INDEX_IN_EXCHANGE",
                    "node_id": nid,
                    "path": f"{path}.{k}",
                    "message": f"Layer 1 forbids topology selector '{k}'.",
                })
            else:
                _check_forbidden_topo(v, f"{path}.{k}", nid, gaps)
    elif isinstance(obj, list):
        for i, item in enumerate(obj):
            _check_forbidden_topo(item, f"{path}[{i}]", nid, gaps)


def tighten_ir_to_profile(
    graph: dict[str, Any],
    *,
    profile: str = "1.2",
    artifact: dict[str, Any] | None = None,
    allow_partial: bool = False,
) -> dict[str, Any]:
    """Tighten a SolidWorks Layer 0 Feature Graph IR to a validated CrossCAD-IR Layer 1 graph."""
    if profile not in ("1.0", "1.1", "1.2", "1.3", "1.4"):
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

            # 5a) Circle radius -> diameter
            if isinstance(node.get("profile"), list):
                for prim in node["profile"]:
                    if isinstance(prim, dict) and prim.get("kind") == "circle":
                        if prim.get("diameter") is None and isinstance(prim.get("radius"), (int, float)):
                            prim["diameter"] = float(prim["radius"]) * 2.0
                        prim.pop("radius", None)

        # 5b) Helix reverse -> reverse_direction
        elif ntype == "helix":
            if "reverse" in node and "reverse_direction" not in node:
                node["reverse_direction"] = bool(node["reverse"])

        # 5b2) revolve: always emit explicit operation (Profile 1.3 PR #49 errata)
        elif ntype == "revolve":
            if "operation" not in node or node.get("operation") is None:
                node["operation"] = "boss"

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
        elif ntype == "surface_revolve" and profile in ("1.3", "1.4"):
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

        # 5e3) surface_offset (v1.3/v1.4): must be open sheet body (closed=false)
        elif ntype == "surface_offset" and profile in ("1.3", "1.4"):
            if node.get("closed") is True:
                gaps.append({
                    "code": "CROSSCAD_PROFILE_INVALID",
                    "node_id": nid,
                    "message": f"Profile {profile} surface_offset requires open sheet body (closed=false).",
                })
            else:
                node.setdefault("closed", False)

        # 5e4) cosmetic_thread & hole (v1.4 RFC-003 invariants)
        elif ntype == "cosmetic_thread" and profile == "1.4":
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

        elif ntype == "hole" and profile == "1.4":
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

        # 5f) extrude: convert SW canonical_datum zero-offset flipped frames -> sketch_frame
        elif ntype == "extrude" and input_basis != "sketch_frame":
            if node.get("end", "blind") not in ("mid_plane", "through_all_both"):
                sk_id = node.get("sketch")
                sinfo = sketch_info.get(sk_id) if isinstance(sk_id, str) else None
                if sinfo is not None:
                    s_frame, s_datum, s_off = sinfo
                    if s_frame is not None and s_datum in _CANONICAL_FRAMES and abs(s_off) <= 1e-9:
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

        # Remaining forbidden topology keys & fake zero anchors -> GAP
        _check_forbidden_topo(node, f"nodes.{nid}", nid, gaps)
        _check_zero_anchors(node, f"nodes.{nid}", nid, gaps)

    # 6) Graph-level declarations
    out_graph: dict[str, Any] = {}
    for k, v in src.items():
        if k not in ("nodes", "schema_version", "units", "source_cad", "extrude_direction_basis",
                     "extensions_used", "extensions_required", "document_type"):
            out_graph[k] = v
    out_graph["schema_version"] = f"crosscad-ir/{profile}"
    if profile == "1.4":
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

    # 7) Self-check via crosscad_ir.validate() when installed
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

    return {
        "ok": True,
        "profile": profile,
        "ir": out_graph,
        "gaps": [],
        "errors": [],
        "warnings": warnings,
        "omitted_nodes": omitted_nodes,
    }
