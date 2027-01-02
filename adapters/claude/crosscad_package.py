"""S3 (v0.17.1): Official `crosscad-package/1` self-contained cross-machine IR package exporter & verifier.

Exports SolidWorks analysis artifacts or (part_key, ir_graph, baseline) entries into a portable
`crosscad-package/1` directory with:
- `manifest.json` (ASCII-safe `part_key` <-> `source_name` mapping, `build_order`, units="meters")
- `parts/<part_key>.ir.json` (`crosscad-ir/1.0`, zero hardcoded absolute paths)
- `parts/<part_key>.baseline.json` (authoritative SI mass/bbox/topology + SW 300-face bbox `basis`)
- `assemblies/<asm_key>.ir.json` & `.baseline.json` (component paths rewritten to relative `part_key`)
- `compatibility.json` (per-node Core / Expanded / Ext / GAP-v1 tier classification)
- `hashes.json` (UTF-8 SHA-256 manifest of every file in the package)
"""
from __future__ import annotations

import argparse
import copy
import datetime
import hashlib
import json
import math
import os
import re
import sys
from typing import Any

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if os.path.join(_REPO_ROOT, "compiler", "solidworks") not in sys.path:
    sys.path.insert(0, os.path.join(_REPO_ROOT, "compiler", "solidworks"))

from pycompiler import ir_schema  # noqa: E402

PACKAGE_SCHEMA_VERSION = "crosscad-package/1"
IR_SCHEMA_VERSION = "crosscad-ir/1.0"


def _import_crosscad_export():
    """Support both package import (`python -m adapters.claude.crosscad_package`) and direct script execution."""
    try:
        from . import crosscad_export as _ce  # noqa: PLC0415
        return _ce
    except ImportError:
        _here = os.path.dirname(os.path.abspath(__file__))
        if _here not in sys.path:
            sys.path.insert(0, _here)
        import crosscad_export as _ce  # noqa: PLC0415
        return _ce


def _read_repo_version() -> str:
    """Read repo VERSION file so emitted package manifests never carry a stale generator version."""
    vpath = os.path.join(_REPO_ROOT, "VERSION")
    try:
        with open(vpath, "r", encoding="utf-8") as fh:
            ver = fh.read().strip()
            if ver:
                return ver
    except OSError:
        pass
    return "0.36.7"

# §6.1 tier classification for compatibility.json preflight report
NODE_TIERS: dict[str, str] = {
    "sketch": "Core",
    "extrude": "Core",
    "revolve": "Core",
    "fillet": "Core",
    "chamfer": "Core",
    "hole": "Core",
    "shell": "Core",
    "mirror": "Core",
    "linear_pattern": "Core",
    "circular_pattern": "Core",
    "rib": "Core",
    "surface_extrude": "Core",
    "surface_planar": "Core",
    "knit_surface": "Core",
    "thicken": "Core",
    "combine": "Core",
    "move_copy_body": "Core",
    "component": "Core",
    "mate": "Core",
    "box": "Expanded",
    "mirror_body": "Expanded",
    "loft": "Ext",
    "sweep": "Ext",
    "curve_pattern": "Ext",
    "sketch_3d": "Ext",
    "helix": "Ext",
    "sheet_metal": "Ext",
    "sketched_bend": "Ext",
    "edge_flange": "Ext",
    "surface_loft": "Ext",
    "surface_revolve": "Ext",
    "surface_sweep": "Ext",
    "surface_offset": "Ext",
    "surface_fill": "Ext",
    "surface_cut": "Core",
    "var_fillet": "Ext",
    "draft": "Core",
    "cosmetic_thread": "Core",
    "trim_surface": "Ext",
    "hem": "GAP-v1",
}


def sanitize_part_key(raw_name: str, fallback: str = "part") -> str:
    """Convert any Unicode/localized CAD filename to a Creo+SW safe ASCII key: ^[a-z][a-z0-9_]{0,30}$."""
    stem = os.path.splitext(os.path.basename(str(raw_name or "")))[0].lower()
    cleaned = re.sub(r"[^a-z0-9_]+", "_", stem).strip("_")
    if not cleaned:
        cleaned = fallback
    if not cleaned[0].isalpha():
        cleaned = "p_" + cleaned
    return cleaned[:31]


def _atomic_write_json(path: str, payload: Any) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _sha256_lf_file(path: str) -> str:
    with open(path, "rb") as fh:
        data = fh.read().replace(b"\r\n", b"\n")
    return hashlib.sha256(data).hexdigest()


def extract_baseline_from_artifact(artifact: dict) -> dict:
    """Extract a normalized `crosscad-package/1` baseline dict from a SW `*.analysis.json` artifact."""
    recipe = artifact.get("recipe") or {}
    geom = recipe.get("geometry") or {}
    mp = recipe.get("mass_properties") or {}
    bbox = recipe.get("bbox") or geom.get("bounding_box") or artifact.get("bbox") or {}
    existing_tight_bbox = recipe.get("tight_bbox_m") if isinstance(recipe.get("tight_bbox_m"), dict) else None
    ident = artifact.get("identity") or {}
    mat = recipe.get("material") or {}

    faces_cnt = geom.get("faces")
    raw_bbox_method = geom.get("bbox_method") or bbox.get("bbox_method")
    if raw_bbox_method == "extreme_point_tight":
        bbox_basis = "solidworks_GetExtremePoint_tight"
    elif raw_bbox_method == "component_extreme_point_world_tight":
        bbox_basis = "solidworks_GetExtremePoint_world_tight"
    elif raw_bbox_method == "hybrid_extreme_point_with_box_fallback":
        bbox_basis = "solidworks_hybrid_extreme_point_with_box_fallback"
    elif raw_bbox_method == "body_box_conservative":
        bbox_basis = "solidworks_GetBodyBox_conservative"
    else:
        bbox_basis = (
            "solidworks_GetExtremePoint_tight (faces<=300)"
            if isinstance(faces_cnt, int) and faces_cnt <= 300
            else "solidworks_GetBodyBox (faces>300)"
        )

    bmin = None
    bmax = None
    if all(isinstance(bbox.get(k), (int, float)) for k in ("min_x", "min_y", "min_z", "max_x", "max_y", "max_z")):
        bmin = [float(bbox["min_x"]), float(bbox["min_y"]), float(bbox["min_z"])]
        bmax = [float(bbox["max_x"]), float(bbox["max_y"]), float(bbox["max_z"])]
    elif isinstance(bbox.get("min"), list) and isinstance(bbox.get("max"), list):
        bmin = [float(v) for v in bbox["min"][:3]]
        bmax = [float(v) for v in bbox["max"][:3]]

    cg = mp.get("center_of_mass_m")
    if cg is None:
        cg_obj = mp.get("cg")
        if isinstance(cg_obj, dict) and all(isinstance(cg_obj.get(k), (int, float)) for k in ("x", "y", "z")):
            cg = [float(cg_obj["x"]), float(cg_obj["y"]), float(cg_obj["z"])]
        elif isinstance(cg_obj, list) and len(cg_obj) >= 3:
            cg = [float(v) for v in cg_obj[:3]]
        elif all(isinstance(mp.get(k), (int, float)) for k in ("cx", "cy", "cz")):
            cg = [float(mp["cx"]), float(mp["cy"]), float(mp["cz"])]

    inertia = {}
    nested_in = mp.get("inertia_com_kg_m2") if isinstance(mp.get("inertia_com_kg_m2"), dict) else {}
    for k in ("Ixx", "Iyy", "Izz", "Ixy", "Ixz", "Iyz"):
        val = nested_in.get(k) if isinstance(nested_in.get(k), (int, float)) else mp.get(k)
        if isinstance(val, (int, float)):
            inertia[k] = float(val)
    if inertia:
        inertia["inertia_product_sign"] = (
            nested_in.get("inertia_product_sign")
            or mp.get("inertia_product_sign")
            or "solidworks_engineering"
        )

    vol_m3 = mp.get("volume") if mp.get("volume") is not None else mp.get("volume_m3")
    area_m2 = mp.get("surface_area") if mp.get("surface_area") is not None else mp.get("surface_area_m2")
    baseline: dict[str, Any] = {
        "units": "SI (meters, kg, kg*m^2)",
        "source_cad": "solidworks",
        "source_sha256": ident.get("source_hash"),
        "material_density_kg_m3": float(mat.get("density_kg_m3") or mp.get("density") or 1000.0),
        "topology": {
            "bodies": geom.get("bodies"),
            "surface_bodies": geom.get("surface_bodies", 0),
            "faces": faces_cnt,
            "edges": geom.get("edges"),
            "vertices": geom.get("vertices"),
        },
        "face_type_census": geom.get("face_type_census"),
        "mass_properties": {
            "volume_m3": vol_m3,
            "surface_area_m2": area_m2,
            "center_of_mass_m": cg,
            "inertia_com_kg_m2": inertia or None,
        },
    }
    if vol_m3 is not None:
        baseline["volume_m3"] = vol_m3
    if area_m2 is not None:
        baseline["surface_area_m2"] = area_m2
    if cg is not None:
        baseline["center_of_mass_m"] = cg
    if inertia:
        baseline["inertia_com_kg_m2"] = inertia
    if bmin is not None and bmax is not None:
        baseline["tight_bbox_m"] = {
            "min": bmin,
            "max": bmax,
            "size": [round(bmax[i] - bmin[i], 9) for i in range(3)],
            "basis": bbox_basis,
        }
    elif existing_tight_bbox is not None and isinstance(existing_tight_bbox.get("min"), list) and isinstance(existing_tight_bbox.get("max"), list):
        baseline["tight_bbox_m"] = copy.deepcopy(existing_tight_bbox)
    bodies = recipe.get("bodies") or geom.get("bodies_detail") or []
    if isinstance(bodies, list) and bodies:
        bvols = sorted(
            float(b["volume"]) for b in bodies
            if isinstance(b, dict) and isinstance(b.get("volume"), (int, float)) and float(b["volume"]) > 0
        )
        if bvols:
            baseline["per_body_volumes_m3_sorted"] = bvols
    return baseline


def classify_ir_compatibility(graph: dict) -> dict:
    """Classify all IR nodes by §6.1 tier for compatibility.json."""
    counts = {"Core": 0, "Expanded": 0, "Ext": 0, "GAP-v1": 0}
    gaps: list[dict[str, str]] = []
    for node in graph.get("nodes") or []:
        if not isinstance(node, dict):
            continue
        ntype = str(node.get("type") or "")
        tier = NODE_TIERS.get(ntype, "GAP-v1")
        counts[tier] = counts.get(tier, 0) + 1
        if tier == "GAP-v1":
            gaps.append({"node_id": str(node.get("id") or ""), "type": ntype, "reason": "outside v1.0 Core/Ext whitelist"})
    return {"tier_counts": counts, "gaps": gaps}


def _verify_assembly_origin_anchors(
    asm_graph: dict[str, Any],
    exported_part_irs: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Verify genuine [0, 0, 0] mate anchors against exported part sketch geometry before stamping origin_anchor_verified."""
    verified: list[dict[str, Any]] = []
    comp_to_pk: dict[str, str] = {}
    for node in asm_graph.get("nodes") or []:
        if not isinstance(node, dict) or node.get("type") != "component":
            continue
        cid = str(node.get("id") or "")
        src = node.get("source") if isinstance(node.get("source"), dict) else {}
        pk = str(src.get("part_key") or "").strip()
        if cid and pk:
            comp_to_pk[cid] = pk

    def _is_centered_circle_or_arc(part_ir: dict[str, Any], req_r: float | None) -> float | None:
        for pnode in part_ir.get("nodes") or []:
            if not isinstance(pnode, dict) or pnode.get("type") != "sketch":
                continue
            frame = pnode.get("frame") if isinstance(pnode.get("frame"), dict) else {}
            orig = frame.get("origin") if isinstance(frame.get("origin"), list) and len(frame.get("origin")) >= 3 else [0.0, 0.0, 0.0]
            xdir = frame.get("xdir") if isinstance(frame.get("xdir"), list) and len(frame.get("xdir")) >= 3 else [1.0, 0.0, 0.0]
            ydir = frame.get("ydir") if isinstance(frame.get("ydir"), list) and len(frame.get("ydir")) >= 3 else [0.0, 1.0, 0.0]
            for prim in pnode.get("profile") or []:
                if not isinstance(prim, dict) or prim.get("kind") not in ("circle", "arc"):
                    continue
                cx = prim.get("cx")
                cy = prim.get("cy")
                if not (isinstance(cx, (int, float)) and isinstance(cy, (int, float))):
                    continue
                pr: float | None = None
                if isinstance(prim.get("diameter"), (int, float)) and float(prim["diameter"]) > 0:
                    pr = float(prim["diameter"]) / 2.0
                elif isinstance(prim.get("radius"), (int, float)) and float(prim["radius"]) > 0:
                    pr = float(prim["radius"])
                elif isinstance(prim.get("x1"), (int, float)) and isinstance(prim.get("y1"), (int, float)):
                    pr = math.hypot(float(prim["x1"]) - float(cx), float(prim["y1"]) - float(cy))
                if pr is None or pr <= 0:
                    continue
                p3x = float(orig[0]) + float(cx) * float(xdir[0]) + float(cy) * float(ydir[0])
                p3y = float(orig[1]) + float(cx) * float(xdir[1]) + float(cy) * float(ydir[1])
                p3z = float(orig[2]) + float(cx) * float(xdir[2]) + float(cy) * float(ydir[2])
                axis_dist = min(math.hypot(p3x, p3y), math.hypot(p3x, p3z), math.hypot(p3y, p3z))
                if axis_dist < 1e-6 and (req_r is None or abs(pr - req_r) < 1e-5):
                    return pr
        return None

    for node in asm_graph.get("nodes") or []:
        if not isinstance(node, dict) or node.get("type") != "mate":
            continue
        for side in node.get("sides") or []:
            if not isinstance(side, dict):
                continue
            anchor = side.get("anchor")
            if not isinstance(anchor, dict) or anchor.get("origin_anchor_verified") is True:
                continue
            near = anchor.get("near")
            if not (isinstance(near, list) and len(near) == 3 and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in near)):
                continue
            if math.sqrt(float(near[0]) ** 2 + float(near[1]) ** 2 + float(near[2]) ** 2) >= 1e-9:
                continue
            comp_id = str(side.get("component") or "")
            pkey = comp_to_pk.get(comp_id)
            part_ir = exported_part_irs.get(pkey) if pkey else None
            if not isinstance(part_ir, dict):
                continue
            akind = str(anchor.get("kind") or "")
            if akind == "origin":
                anchor["origin_anchor_verified"] = True
                verified.append({
                    "mate_id": str(node.get("id") or ""),
                    "component": comp_id,
                    "part_key": pkey,
                    "kind": akind,
                    "evidence": "explicit_origin_kind",
                })
            elif akind in ("cylinder", "circle", "cone"):
                dvec = anchor.get("dir")
                dir_ok = (
                    isinstance(dvec, list)
                    and len(dvec) == 3
                    and all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)) for v in dvec)
                    and abs(math.sqrt(sum(float(v) ** 2 for v in dvec)) - 1.0) <= 1e-6
                )
                req_r = float(anchor["radius"]) if isinstance(anchor.get("radius"), (int, float)) and not isinstance(anchor.get("radius"), bool) and float(anchor["radius"]) > 0 else None
                if not dir_ok or req_r is None:
                    continue
                matched_r = _is_centered_circle_or_arc(part_ir, req_r)
                if matched_r is not None:
                    anchor["origin_anchor_verified"] = True
                    verified.append({
                        "mate_id": str(node.get("id") or ""),
                        "component": comp_id,
                        "part_key": pkey,
                        "kind": akind,
                        "radius": matched_r,
                        "evidence": "part_sketch_centered_circle_or_arc",
                    })
    return verified


def export_crosscad_package(
    output_dir: str,
    *,
    parts: list[dict[str, Any]] | None = None,
    assemblies: list[dict[str, Any]] | None = None,
    source_version: str = "",
    generator_version: str = "",
    profile: str = "1.0",
    allow_partial: bool = False,
    strict_profile: bool = False,
) -> dict[str, Any]:
    """Export parts and/or assemblies into a self-contained `crosscad-package/1` directory.

    Each entry in `parts` / `assemblies` accepts:
      - `source_name`: original filename or part label
      - `part_key` (optional): ASCII-safe key (auto-generated if omitted)
      - `ir`: Feature Graph IR dict (normalized to `crosscad-ir/<profile>`)
      - `baseline`: baseline dict (optional; empty dict if unavailable)
      - OR `artifact_path`: path to an existing `*.analysis.json` (auto-extracts `ir` & `baseline`)

    SW-04: When `strict_profile=True` or `profile in ('1.1', '1.2')`, runs
    `crosscad_export.tighten_ir_to_profile()` and refuses to emit invalid `.ir.json` files
    (recording GAP/errors in `compatibility.json` with `status='SKIPPED_INVALID'`).
    """
    out_root = os.path.abspath(output_dir)
    os.makedirs(out_root, exist_ok=True)
    target_ir_schema = f"crosscad-ir/{profile}"
    gen_ver = (generator_version or "").strip() or _read_repo_version()
    use_tightener = bool(strict_profile or profile in ("1.1", "1.2", "1.3", "1.4"))
    skipped_parts: list[dict[str, Any]] = []
    skipped_part_keys_cf: set[str] = set()
    exported_part_keys_cf: set[str] = set()
    exported_asm_keys_cf: set[str] = set()
    skipped_assemblies: list[dict[str, Any]] = []
    exported_part_irs: dict[str, dict[str, Any]] = {}
    all_pkg_gaps: list[dict[str, Any]] = []

    used_keys: set[str] = set()
    part_records: list[dict[str, Any]] = []
    part_meta_records: list[dict[str, Any]] = []
    first_part_node_count = 0
    source_to_part_key: dict[str, str] = {}
    compat_parts: dict[str, Any] = {}
    build_order: list[str] = []

    def _alloc_key(raw: str, prefix: str) -> str:
        base = sanitize_part_key(raw, fallback=prefix)
        key = base
        idx = 2
        while key in used_keys:
            suffix = f"_{idx}"
            key = base[: 31 - len(suffix)] + suffix
            idx += 1
        used_keys.add(key)
        return key

    for item in parts or []:
        art = None
        if item.get("artifact_path"):
            with open(os.path.abspath(item["artifact_path"]), "r", encoding="utf-8-sig") as fh:
                art = json.load(fh)
        src_name = item.get("source_name") or (
            os.path.basename((art.get("identity") or {}).get("source_path") or "") if art else ""
        ) or item.get("part_key") or "part"
        pkey = _alloc_key(item.get("part_key") or src_name, "part")

        ir_graph = copy.deepcopy(item.get("ir") or ((art.get("ir") or {}).get("graph") if art else None))
        if not isinstance(ir_graph, dict) or not ir_graph.get("nodes"):
            raise ValueError(f"Part '{src_name}' has no executable IR graph to export.")
        omitted_for_part: list[dict[str, Any]] = []
        if use_tightener:
            crosscad_export = _import_crosscad_export()
            exp = crosscad_export.tighten_ir_to_profile(
                ir_graph, profile=profile, artifact=art, allow_partial=allow_partial
            )
            if not exp["ok"]:
                compat_parts[pkey] = {
                    "status": "SKIPPED_INVALID",
                    "l0_rebuildable": True,
                    "skip_reason": "profile_gap",
                    "gaps": exp["gaps"],
                    "errors": exp["errors"],
                    "warnings": exp["warnings"],
                }
                for g in exp["gaps"]:
                    all_pkg_gaps.append({"scope": pkey, **g})
                for err_msg in exp["errors"]:
                    all_pkg_gaps.append({"scope": pkey, "code": "SKIPPED_INVALID_ERROR", "message": str(err_msg)})
                skipped_parts.append({"part_key": pkey, "source_name": src_name, "gaps": exp["gaps"], "errors": exp["errors"]})
                _src_base = os.path.basename(src_name)
                _src_stem = os.path.splitext(_src_base)[0]
                for _alias in (pkey, _src_base, _src_stem, sanitize_part_key(src_name)):
                    if _alias:
                        skipped_part_keys_cf.add(_alias.casefold())
                continue
            ir_graph = exp["ir"]
            omitted_for_part = list(exp.get("omitted_nodes") or [])
        else:
            ir_graph = ir_schema.normalize_crosscad_ir(ir_graph)
            ir_graph["schema_version"] = target_ir_schema
            ir_graph["units"] = "meters"
            ir_graph.setdefault("document_type", "part")

        baseline = copy.deepcopy(item.get("baseline")) if isinstance(item.get("baseline"), dict) else (
            extract_baseline_from_artifact(art) if art else {}
        )

        ir_rel = f"parts/{pkey}.ir.json"
        bl_rel = f"parts/{pkey}.baseline.json"
        ir_abs = os.path.join(out_root, ir_rel)
        bl_abs = os.path.join(out_root, bl_rel)
        _atomic_write_json(ir_abs, ir_graph)
        _atomic_write_json(bl_abs, baseline)

        p_compat = classify_ir_compatibility(ir_graph)
        if omitted_for_part:
            p_compat["partial"] = True
            p_compat["omitted_nodes"] = omitted_for_part
            p_compat["tier_counts"]["GAP-v1"] = p_compat["tier_counts"].get("GAP-v1", 0) + len(omitted_for_part)
            for om in omitted_for_part:
                gap_entry = {
                    "node_id": str(om.get("id") or ""),
                    "type": str(om.get("type") or ""),
                    "reason": str(om.get("reason") or "GAP_UNSUPPORTED_NODE_V1"),
                    "omitted": True,
                }
                p_compat["gaps"].append(gap_entry)
                all_pkg_gaps.append({"scope": pkey, **gap_entry})
        compat_parts[pkey] = p_compat
        exported_part_irs[pkey] = ir_graph
        exported_part_keys_cf.add(pkey.casefold())
        ir_sha_lf = _sha256_lf_file(ir_abs)
        bl_sha_lf = _sha256_lf_file(bl_abs)
        if not part_records:
            first_part_node_count = len(ir_graph.get("nodes") or [])
        part_records.append({
            "path": ir_rel,
            "sha256": ir_sha_lf,
            "baseline_path": bl_rel,
            "baseline_sha256": bl_sha_lf,
        })
        part_meta_records.append({
            "part_key": pkey,
            "source_name": src_name,
            "path": ir_rel,
            "baseline_path": bl_rel,
        })
        build_order.append(pkey)
        source_to_part_key[os.path.basename(src_name).casefold()] = pkey
        source_to_part_key[os.path.splitext(os.path.basename(src_name))[0].casefold()] = pkey
        source_to_part_key[pkey.casefold()] = pkey

    asm_records: list[dict[str, Any]] = []
    asm_meta_records: list[dict[str, Any]] = []
    top_asm_bl_rel = ""
    top_asm_bl_sha = ""
    top_asm_comp_count = 0
    top_asm_mate_count = 0
    compat_asms: dict[str, Any] = {}
    for item in assemblies or []:
        art = None
        if item.get("artifact_path"):
            with open(os.path.abspath(item["artifact_path"]), "r", encoding="utf-8-sig") as fh:
                art = json.load(fh)
        src_name = item.get("source_name") or (
            os.path.basename((art.get("identity") or {}).get("source_path") or "") if art else ""
        ) or item.get("part_key") or "assembly"
        akey = _alloc_key(item.get("part_key") or src_name, "asm")

        ir_graph = copy.deepcopy(item.get("ir") or ((art.get("ir") or {}).get("graph") if art else None))
        if not isinstance(ir_graph, dict) or not ir_graph.get("nodes"):
            raise ValueError(f"Assembly '{src_name}' has no executable IR graph to export.")
        ir_graph.setdefault("document_type", "assembly")

        # Rewrite every component.source.path to package-relative part_key reference (zero absolute paths!)
        for node in ir_graph.get("nodes") or []:
            if isinstance(node, dict) and node.get("type") == "component":
                src = node.get("source")
                if not isinstance(src, dict):
                    continue
                pk_in = str(src.get("part_key") or "").strip()
                known_pk = source_to_part_key.get(pk_in.casefold()) if pk_in else None
                if src.get("path"):
                    base_nm = os.path.basename(str(src["path"]).replace("\\", "/"))
                    stem_nm = os.path.splitext(base_nm)[0]
                    matched_key = (
                        source_to_part_key.get(base_nm.casefold())
                        or source_to_part_key.get(stem_nm.casefold())
                        or known_pk
                        or sanitize_part_key(stem_nm)
                    )
                    src["part_key"] = matched_key
                    src["path"] = f"parts/{matched_key}.ir.json"
                elif known_pk:
                    # part_key references a known exported leaf part: supply package-relative path too.
                    # Subassembly part_key references are intentionally left untouched (not leaf parts).
                    src["part_key"] = known_pk
                    src["path"] = f"parts/{known_pk}.ir.json"

        # v0.36.8 (R1): Never emit an assembly containing dangling component references to skipped/missing parts.
        pruned_components: list[dict[str, Any]] = []
        pruned_mates: list[dict[str, Any]] = []
        dangling_comps: list[tuple[str, str]] = []
        has_parts_input = bool(parts)
        for node in ir_graph.get("nodes") or []:
            if not (isinstance(node, dict) and node.get("type") == "component"):
                continue
            src = node.get("source")
            if not isinstance(src, dict):
                continue
            target_pk = str(src.get("part_key") or "").strip().casefold()
            src_path = str(src.get("path") or "").replace("\\", "/")
            is_missing = False
            if target_pk and target_pk in skipped_part_keys_cf:
                is_missing = True
            elif has_parts_input and (src_path.startswith("parts/") or target_pk):
                if target_pk not in exported_part_keys_cf and target_pk not in exported_asm_keys_cf:
                    is_missing = True
            if is_missing:
                dangling_comps.append((str(node.get("id") or ""), str(src.get("part_key") or src_path)))

        if dangling_comps:
            missing_pks = sorted({pk for _cid, pk in dangling_comps if pk})
            if not allow_partial:
                gap_list = [{
                    "code": "PACKAGE_COMPONENT_REF_BROKEN",
                    "node_id": cid,
                    "part_key": pk,
                    "message": f"Component '{cid}' references missing/skipped part '{pk}'.",
                } for cid, pk in dangling_comps]
                err_msg = f"Assembly '{src_name}' references missing/skipped part(s): {', '.join(missing_pks)}."
                compat_asms[akey] = {
                    "status": "SKIPPED_INVALID",
                    "gaps": gap_list,
                    "errors": [err_msg],
                    "warnings": [],
                }
                for g in gap_list:
                    all_pkg_gaps.append({"scope": akey, **g})
                all_pkg_gaps.append({"scope": akey, "code": "SKIPPED_INVALID_ERROR", "message": err_msg})
                skipped_assemblies.append({
                    "asm_key": akey,
                    "source_name": src_name,
                    "gaps": gap_list,
                    "errors": [err_msg],
                })
                continue

            dangling_ids = {cid for cid, _pk in dangling_comps if cid}
            kept_asm_nodes: list[dict[str, Any]] = []
            for node in ir_graph.get("nodes") or []:
                if not isinstance(node, dict):
                    continue
                ntype = node.get("type")
                nid = str(node.get("id") or "")
                if ntype == "component" and nid in dangling_ids:
                    src = node.get("source") if isinstance(node.get("source"), dict) else {}
                    pruned_components.append({
                        "id": nid,
                        "part_key": str(src.get("part_key") or src.get("path") or ""),
                        "reason": "missing_part_ir",
                    })
                    continue
                if ntype == "mate":
                    ref_cids: set[str] = set()
                    if isinstance(node.get("sides"), list):
                        for s in node["sides"]:
                            if isinstance(s, dict) and s.get("component") is not None:
                                ref_cids.add(str(s["component"]))
                    for side_key in ("a", "b"):
                        side = node.get(side_key)
                        if isinstance(side, dict) and side.get("component") is not None:
                            ref_cids.add(str(side["component"]))
                    if ref_cids & dangling_ids:
                        pruned_mates.append({
                            "id": nid,
                            "type": str(node.get("mate_type") or "mate"),
                            "reason": "references_pruned_component",
                        })
                        continue
                if ntype == "belt_chain" or isinstance(node.get("pulleys"), list):
                    pulleys = node.get("pulleys") or []
                    pulley_cids = {
                        str(pul["component"]) for pul in pulleys
                        if isinstance(pul, dict) and pul.get("component") is not None
                    }
                    if pulley_cids & dangling_ids:
                        pruned_mates.append({
                            "id": nid,
                            "type": str(ntype or "belt_chain"),
                            "reason": "references_pruned_component",
                        })
                        continue
                kept_asm_nodes.append(node)
            ir_graph["nodes"] = kept_asm_nodes
            remaining_comps = sum(1 for n in kept_asm_nodes if isinstance(n, dict) and n.get("type") == "component")
            if remaining_comps == 0:
                gap_list = [{
                    "code": "EMPTY_ASSEMBLY_AFTER_PRUNE",
                    "node_id": akey,
                    "message": f"Assembly '{src_name}' has 0 remaining components after pruning dangling refs ({', '.join(missing_pks)}).",
                }]
                err_msg = gap_list[0]["message"]
                compat_asms[akey] = {
                    "status": "SKIPPED_INVALID",
                    "pruned_components": pruned_components,
                    "pruned_mates": pruned_mates,
                    "gaps": gap_list,
                    "errors": [err_msg],
                    "warnings": [],
                }
                for g in gap_list:
                    all_pkg_gaps.append({"scope": akey, **g})
                skipped_assemblies.append({
                    "asm_key": akey,
                    "source_name": src_name,
                    "gaps": gap_list,
                    "errors": [err_msg],
                })
                continue

        verified_origin = _verify_assembly_origin_anchors(ir_graph, exported_part_irs)
        omitted_for_asm: list[dict[str, Any]] = []
        if use_tightener:
            crosscad_export = _import_crosscad_export()
            exp = crosscad_export.tighten_ir_to_profile(
                ir_graph, profile=profile, artifact=art, allow_partial=allow_partial
            )
            if not exp["ok"]:
                compat_asms[akey] = {
                    "status": "SKIPPED_INVALID",
                    "gaps": exp["gaps"],
                    "errors": exp["errors"],
                    "warnings": exp["warnings"],
                }
                for g in exp["gaps"]:
                    all_pkg_gaps.append({"scope": akey, **g})
                for err_msg in exp["errors"]:
                    all_pkg_gaps.append({"scope": akey, "code": "SKIPPED_INVALID_ERROR", "message": str(err_msg)})
                skipped_assemblies.append({
                    "asm_key": akey,
                    "source_name": src_name,
                    "gaps": exp["gaps"],
                    "errors": exp["errors"],
                })
                continue
            ir_graph = exp["ir"]
            omitted_for_asm = list(exp.get("omitted_nodes") or [])
        else:
            ir_graph["schema_version"] = target_ir_schema
            ir_graph["units"] = "meters"
            ir_graph["document_type"] = "assembly"

        baseline = copy.deepcopy(item.get("baseline")) if isinstance(item.get("baseline"), dict) else (
            extract_baseline_from_artifact(art) if art else {}
        )
        ir_rel = f"assemblies/{akey}.ir.json"
        bl_rel = f"assemblies/{akey}.baseline.json"
        ir_abs = os.path.join(out_root, ir_rel)
        bl_abs = os.path.join(out_root, bl_rel)
        _atomic_write_json(ir_abs, ir_graph)
        _atomic_write_json(bl_abs, baseline)

        asm_compat = classify_ir_compatibility(ir_graph)
        # P6.3: Explicitly disclose omitted mates (incl. derived_from="belt") and belt_chain nodes
        omitted_mates_art: list[dict[str, Any]] = []
        if isinstance(art, dict):
            raw_om = (art.get("ir") or {}).get("omitted_mates") if isinstance(art.get("ir"), dict) else None
            seen_om_names: set[str] = set()
            if isinstance(raw_om, list):
                for om in raw_om:
                    if isinstance(om, dict):
                        om_nm = str(om.get("name") or "")
                        seen_om_names.add(om_nm)
                        omitted_mates_art.append(dict(om))
            raw_recipe_mates = ((art.get("recipe") or {}).get("mates") or {}).get("mates") if isinstance(art.get("recipe"), dict) else None
            if isinstance(raw_recipe_mates, list):
                for rm in raw_recipe_mates:
                    if not isinstance(rm, dict):
                        continue
                    if str(rm.get("derived_from") or "").strip().lower() == "belt":
                        rm_nm = str(rm.get("name") or "")
                        if rm_nm not in seen_om_names:
                            seen_om_names.add(rm_nm)
                            omitted_mates_art.append({
                                "name": rm_nm,
                                "type": str(rm.get("type") or "gear").strip().lower(),
                                "reason": "derived_from_belt",
                            })
        if omitted_for_asm or omitted_mates_art or pruned_components or pruned_mates:
            asm_compat["partial"] = True
        if pruned_components:
            asm_compat["pruned_components"] = pruned_components
            for pc in pruned_components:
                gap_entry = {
                    "code": "PRUNED_DANGLING_COMPONENT",
                    "node_id": str(pc.get("id") or ""),
                    "part_key": str(pc.get("part_key") or ""),
                    "reason": str(pc.get("reason") or "missing_part_ir"),
                    "omitted": True,
                }
                asm_compat["gaps"].append(gap_entry)
                all_pkg_gaps.append({"scope": akey, **gap_entry})
        if pruned_mates:
            asm_compat["pruned_mates"] = pruned_mates
            for pm in pruned_mates:
                gap_entry = {
                    "code": "PRUNED_DANGLING_MATE",
                    "node_id": str(pm.get("id") or ""),
                    "type": str(pm.get("type") or "mate"),
                    "reason": str(pm.get("reason") or "references_pruned_component"),
                    "omitted": True,
                }
                asm_compat["gaps"].append(gap_entry)
                all_pkg_gaps.append({"scope": akey, **gap_entry})
        if omitted_for_asm:
            asm_compat["omitted_nodes"] = omitted_for_asm
            asm_compat["tier_counts"]["GAP-v1"] = asm_compat["tier_counts"].get("GAP-v1", 0) + len(omitted_for_asm)
            for om in omitted_for_asm:
                gap_entry = {
                    "node_id": str(om.get("id") or ""),
                    "type": str(om.get("type") or ""),
                    "reason": str(om.get("reason") or "GAP_UNSUPPORTED_NODE_V1"),
                    "omitted": True,
                }
                asm_compat["gaps"].append(gap_entry)
                all_pkg_gaps.append({"scope": akey, **gap_entry})
        if omitted_mates_art:
            asm_compat["omitted_mates"] = omitted_mates_art
            asm_compat["tier_counts"]["GAP-v1"] = asm_compat["tier_counts"].get("GAP-v1", 0) + len(omitted_mates_art)
            for om in omitted_mates_art:
                gap_entry = {
                    "node_id": str(om.get("name") or ""),
                    "type": str(om.get("type") or "mate"),
                    "reason": str(om.get("reason") or "omitted_mate"),
                    "omitted": True,
                }
                asm_compat["gaps"].append(gap_entry)
                all_pkg_gaps.append({"scope": akey, **gap_entry})
        if verified_origin:
            asm_compat["verified_origin_anchors"] = verified_origin
        compat_asms[akey] = asm_compat
        exported_asm_keys_cf.add(akey.casefold())
        ir_sha_lf = _sha256_lf_file(ir_abs)
        bl_sha_lf = _sha256_lf_file(bl_abs)
        asm_records.append({
            "path": ir_rel,
            "sha256": ir_sha_lf,
        })
        asm_meta_records.append({
            "asm_key": akey,
            "source_name": src_name,
            "path": ir_rel,
            "baseline_path": bl_rel,
        })
        top_asm_bl_rel = bl_rel
        top_asm_bl_sha = bl_sha_lf
        asm_nodes = ir_graph.get("nodes") or []
        top_asm_comp_count = sum(1 for n in asm_nodes if isinstance(n, dict) and n.get("type") == "component")
        top_asm_mate_count = sum(1 for n in asm_nodes if isinstance(n, dict) and n.get("type") == "mate")
        build_order.append(akey)

    generated_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    generator_str = f"MCP_Solidworks_Mechdog/{gen_ver}"

    compatibility = {
        "package_schema": PACKAGE_SCHEMA_VERSION,
        "schema_version": target_ir_schema,
        "source_cad": "solidworks",
        "source_version": source_version,
        "units": "meters",
        "generated_utc": generated_utc,
        "generator": generator_str,
        "build_order": build_order,
        "gaps": all_pkg_gaps,
        "part_metadata": part_meta_records,
        "assembly_metadata": asm_meta_records,
        "parts": compat_parts,
        "assemblies": compat_asms,
    }
    compat_abs = os.path.join(out_root, "compatibility.json")
    _atomic_write_json(compat_abs, compatibility)
    compat_sha = _sha256_lf_file(compat_abs)

    # Never emit an invalid manifest.json lacking ir_file/entry/assembly when every item was skipped.
    if not part_records and not asm_records:
        for stale_name in ("manifest.json", "hashes.json"):
            stale_path = os.path.join(out_root, stale_name)
            if os.path.isfile(stale_path):
                try:
                    os.remove(stale_path)
                except OSError:
                    pass
        return {
            "status": "EMPTY_EXPORT",
            "output_dir": out_root,
            "parts_count": 0,
            "skipped_parts_count": len(skipped_parts),
            "assemblies_count": 0,
            "skipped_assemblies_count": len(skipped_assemblies),
            "file_count": 1,
            "profile": profile,
        }

    source_notes = f"Generated by {generator_str}" + (f" (SolidWorks {source_version})" if source_version else "")
    manifest: dict[str, Any] = {
        "package_schema": PACKAGE_SCHEMA_VERSION,
        "package_version": PACKAGE_SCHEMA_VERSION,
        "kind": "assembly" if asm_records else "part",
        "schema_version": target_ir_schema,
        "source_cad": "solidworks",
        "source_notes": source_notes,
    }
    if asm_records:
        manifest["entry"] = asm_records[-1]["path"]
        manifest["entry_sha256"] = asm_records[-1]["sha256"]
        manifest["baseline_file"] = top_asm_bl_rel
        manifest["baseline_sha256"] = top_asm_bl_sha
        manifest["component_count"] = top_asm_comp_count
        manifest["mate_count"] = top_asm_mate_count
        manifest["assemblies"] = asm_records
        if part_records:
            manifest["parts"] = part_records
    elif part_records:
        manifest["ir_file"] = part_records[0]["path"]
        manifest["ir_sha256"] = part_records[0]["sha256"]
        manifest["node_count"] = first_part_node_count
        manifest["baseline_file"] = part_records[0]["baseline_path"]
        manifest["baseline_sha256"] = part_records[0]["baseline_sha256"]
        manifest["parts"] = part_records
    manifest["compatibility_file"] = "compatibility.json"
    manifest["compatibility_sha256"] = compat_sha
    manifest["gaps"] = all_pkg_gaps
    _atomic_write_json(os.path.join(out_root, "manifest.json"), manifest)

    # Compute SHA-256 of every file in package (excluding hashes.json itself)
    hashes: dict[str, str] = {}
    for root, _dirs, files in os.walk(out_root):
        for fn in sorted(files):
            if fn == "hashes.json" or fn.endswith(".tmp"):
                continue
            full = os.path.join(root, fn)
            rel = os.path.relpath(full, out_root).replace("\\", "/")
            hashes[rel] = _sha256_file(full)
    _atomic_write_json(os.path.join(out_root, "hashes.json"), dict(sorted(hashes.items())))

    return {
        "status": "EXPORTED" if (not skipped_parts and not skipped_assemblies) else "PARTIAL_EXPORT",
        "output_dir": out_root,
        "parts_count": len(part_records),
        "skipped_parts_count": len(skipped_parts),
        "assemblies_count": len(asm_records),
        "skipped_assemblies_count": len(skipped_assemblies),
        "file_count": len(hashes) + 1,
        "profile": profile,
    }


def verify_crosscad_package(
    package_dir: str,
    *,
    profile: str | None = None,
    strict_export: bool = False,
    strict_intent: bool = False,
    strict_fields: bool = False,
    check_dof: bool = False,
) -> list[str]:
    """Verify integrity, relative-path safety, zero hardcoded paths, and official CrossCAD-IR schema/package rules."""
    errors: list[str] = []
    root = os.path.abspath(package_dir)
    hpath = os.path.join(root, "hashes.json")
    mpath = os.path.join(root, "manifest.json")
    if not os.path.isfile(mpath):
        return ["missing manifest.json"]
    if not os.path.isfile(hpath):
        return ["missing hashes.json"]
    with open(hpath, "r", encoding="utf-8") as fh:
        hashes = json.load(fh)
    for rel, expected in hashes.items():
        if ".." in rel.split("/") or os.path.isabs(rel):
            errors.append(f"unsafe relative path in hashes.json: {rel}")
            continue
        full = os.path.join(root, rel)
        if not os.path.isfile(full):
            errors.append(f"missing file: {rel}")
            continue
        actual = _sha256_file(full)
        if actual != expected:
            errors.append(f"sha256 mismatch for {rel}: expected {expected}, got {actual}")
        if rel.endswith(".ir.json"):
            with open(full, "r", encoding="utf-8") as rf:
                txt = rf.read()
            if re.search(r"[A-Za-z]:\\\\|/Users/|/home/", txt):
                errors.append(f"hardcoded absolute path detected in {rel}")

    try:
        import crosscad_ir  # noqa: PLC0415
    except ImportError:
        crosscad_ir = None
    strict_requested = bool(strict_export or strict_intent or strict_fields or check_dof)
    if crosscad_ir is None or not hasattr(crosscad_ir, "verify_package"):
        if strict_requested:
            errors.append(
                "[CROSSCAD_IR_MISSING] crosscad-ir>=1.4.6 is required for strict package verification "
                "(verify_package/dof-audit unavailable)."
            )
    else:
        rep = crosscad_ir.verify_package(
            root,
            profile=profile,
            strict_export=strict_export,
            strict_intent=strict_intent,
            strict_fields=strict_fields,
            check_dof=check_dof,
        )
        for err in rep.errors:
            errors.append(f"[{err['code']}] {err['path']}: {err['message']}")
        if check_dof and isinstance(rep.dof_audit, dict) and not rep.dof_audit.get("ok"):
            errors.append(
                f"[DOF_AUDIT_FAILED] status={rep.dof_audit.get('status_classification')} "
                f"inconsistencies={len(rep.dof_audit.get('geometric_inconsistencies') or [])} "
                f"unresolved={len(rep.dof_audit.get('unresolved_mates') or [])}"
            )
    return errors


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Export or verify a crosscad-package/1 directory.")
    ap.add_argument("--out", required=True, help="Output package directory (or directory to verify)")
    ap.add_argument("--part-artifact", action="append", default=[], help="Path to part *.analysis.json")
    ap.add_argument("--part-ir", action="append", default=[], help="Path to standalone part *.ir.json")
    ap.add_argument("--baseline", default="", help="Optional baseline JSON paired with single --part-ir")
    ap.add_argument("--profile", default="", choices=["", "1.0", "1.1", "1.2", "1.3", "1.4"], help="Target CrossCAD-IR profile (default: '1.0' for export, auto-detect for --verify)")
    ap.add_argument("--strict-profile", action="store_true", help="Tighten & self-check every part against target profile")
    ap.add_argument("--allow-partial", action="store_true", help="Omit unsupported nodes into extensions.solidworks.omitted_features")
    ap.add_argument("--verify", action="store_true", help="Verify an existing package directory")
    ap.add_argument("--strict-export", action="store_true", help="Run CrossCAD-IR verify_export on every IR file when verifying")
    ap.add_argument("--strict-intent", action="store_true", help="Enforce strict 2.0 sketch intent checks when verifying")
    ap.add_argument("--strict-fields", action="store_true", help="Reject undeclared vendor fields when verifying")
    ap.add_argument("--check-dof", action="store_true", help="Run offline 6-DOF assembly audit when verifying")
    args = ap.parse_args(argv)
    if args.verify:
        errs = verify_crosscad_package(
            args.out,
            profile=(args.profile or None),
            strict_export=args.strict_export,
            strict_intent=args.strict_intent,
            strict_fields=args.strict_fields,
            check_dof=args.check_dof,
        )
        if errs:
            print("VERIFY FAILED:\n" + "\n".join(" - " + e for e in errs))
            return 1
        print(f"VERIFY OK: {args.out}")
        return 0
    parts_list: list[dict[str, Any]] = [{"artifact_path": p} for p in args.part_artifact]
    for p in args.part_ir:
        with open(os.path.abspath(p), "r", encoding="utf-8-sig") as fh:
            ir_d = json.load(fh)
        bl_d = None
        if args.baseline and os.path.isfile(args.baseline):
            with open(os.path.abspath(args.baseline), "r", encoding="utf-8-sig") as fh:
                bl_d = json.load(fh)
        parts_list.append({"source_name": os.path.basename(p), "ir": ir_d, "baseline": bl_d})
    res = export_crosscad_package(
        args.out, parts=parts_list, profile=(args.profile or "1.0"),
        strict_profile=args.strict_profile, allow_partial=args.allow_partial,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    failed = (
        res.get("status") == "EMPTY_EXPORT"
        or res.get("skipped_parts_count", 0) > 0
        or res.get("skipped_assemblies_count", 0) > 0
    )
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
