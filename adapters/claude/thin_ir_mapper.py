"""Deterministic, fail-closed Feature Graph mapping for multi-feature solid & sheet-metal parts.

v0.8.0 (Phase 8): Expands automatic deterministic IR generation beyond thin/revolve-only parts to
cover ordinary multi-feature solid parts:
  - sketch (canonical datums in EN/ZH + offset planes + angled planar faces, always with exact frame)
  - extrude (boss/cut, blind/through_all/mid_plane/up_to_next/through_all_both, thin, draft, reversed)
  - revolve (boss/cut, one_direction/mid_plane/two_direction, angle2, reversed, thin)
  - sheet_metal base flange (SMBaseFlange)
  - mirror (MirrorPattern over canonical datum plane referencing earlier mapped nodes)
  - chamfer (when feature reader provides distance + edge midpoints)
  - shell (when feature reader provides thickness + remove_faces)

Unsupported or suppressed features still fail closed (graph=None, status='failed') while preserving
already-mapped prefix nodes in verification.detail.partial_nodes for AI reuse.
"""
from __future__ import annotations

import copy
import math
import re
from typing import Optional


IR_SCHEMA_VERSION = "0.8.0-mechdog-draft"


def _load_recipe_version() -> str:
    """Read authoritative Version from cad-planner/recipe-usage.md (single source of truth)."""
    import os
    recipe_path = os.path.normpath(
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "cad-planner", "recipe-usage.md")
    )
    try:
        with open(recipe_path, "r", encoding="utf-8-sig") as fh:
            head = fh.read(2048)
        m = re.search(r"Version:\s*([0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9._-]+)?)", head)
        if m:
            return m.group(1)
    except OSError:
        pass
    return "0.31.0-mechdog"


RECIPE_VERSION = _load_recipe_version()

# Non-geometric template/configuration/folder records observed in the real feature-tree reader.
_IGNORED_TYPES = frozenset({
    "AnnotationViewFeat",
    "FtrFolder",
    "MeshBodyFeatureFolder",
    "SolidBodyFolder",
    "SurfaceBodyFolder",
    "MaterialFolder",
    "HistoryFolder",
    "EnvFolder",
    "DocFolder",
    "CommentsFolder",
    "SensorFolder",
    "FavoriteFolder",
    "SelectionSetFolder",
    "DetailCabinet",
    "NotesAreaFtrFolder",
    "AmbientLight",
    "DirectionLight",
    "EqnFolder",
    "TableFolder",
    "DesignTableFolder",
    "SurfaceFolder",
    "RefPlane",
    "RefAxis",
    "RefPoint",
    "CoordSys",
    "OriginProfileFeature",
    "ConfigTableFolder",
    "ConfigCommentsFolder",
    "DesignTableFeature",
    "NativeConfigurationTableFeature",
    "SheetMetal",
    "FlatPattern",
    "SketchBitmap",
    "SketchBlockDef",
    # SW 2026 3D Interconnect system folder / container types
    "FeatSurfaceBodyFolder",
    "FeatSolidBodyFolder",
    "RefAxisFtrFolder",
    "RefPlaneFtrFolder",
    "FeatGraphicsBodyFolder",
    "ProfileFtrFolder",
    "CurveFtrFolder",
})


def _is_ignored_feature_type(feature_type: str) -> bool:
    """Return True for non-geometric SolidWorks system/folder/reference tree records.

    Covers explicit `_IGNORED_TYPES` plus conservative `*BodyFolder` / `*FtrFolder`
    container suffixes observed in SW 2026 3D Interconnect feature trees.
    """
    if not feature_type:
        return False
    return (
        feature_type in _IGNORED_TYPES
        or feature_type.endswith("BodyFolder")
        or feature_type.endswith("FtrFolder")
    )
_DATUMS = {
    "Front Plane": "front",
    "Top Plane": "top",
    "Right Plane": "right",
    "前视基准面": "front",
    "上视基准面": "top",
    "右视基准面": "right",
    "front": "front",
    "top": "top",
    "right": "right",
}
_THIN_FIELDS = ("thin", "thin_type", "thin_thickness", "thin_thickness2")
_IMPORTED_BODY_TYPES = frozenset({
    "BaseBody",
    "Imported",
    "MBimport",
    "ImportBody",
    "SavedExtBody",
    "Stock",
    "Import3D",
    "3DInterconnect",
})
_MAPPABLE_BLOCKS = (
    "extrude", "revolve", "base_flange", "mirror", "fillet", "chamfer", "shell", "hole_wizard",
    "surface_extrude", "surface_revolve", "surface_offset", "surface_extend", "surface_cut",
    "trim_surface", "delete_face", "split_line", "move_face", "var_fillet",
    "projected_curve", "surface_boundary", "surface_fill", "knit_surface", "thicken", "ruled_surface", "delete_body",
    "loft", "sweep", "helix", "rib",
    "planar_surface", "untrim_surface", "draft", "split_body", "move_copy_body", "cosmetic_thread",
)


class ThinIrMappingError(ValueError):
    """An expected source-to-IR gap; fail-closed (graph=None) with optional partial_nodes diagnostic."""

    def __init__(self, reason: str, message: str, partial_nodes=None):
        super().__init__(message)
        self.reason = reason
        self.partial_nodes = partial_nodes


def has_auto_features(features: dict) -> bool:
    """Enter when the tree contains at least one mappable parametric feature block."""
    if not isinstance(features, dict):
        return False
    for feature in features.get("features") or []:
        if not isinstance(feature, dict):
            continue
        for kind in _MAPPABLE_BLOCKS:
            if isinstance(feature.get(kind), dict):
                return True
    return False


def _collect_missing_anchor_features(source_features: list) -> list[dict]:
    """Collect features whose edge/plane/region anchors were skipped or unavailable."""
    out: list[dict] = []
    for feat in (source_features or []):
        if not isinstance(feat, dict):
            continue
        fname = feat.get("name") or "<unnamed>"
        ftype = feat.get("type") or "<missing>"
        reason = None
        for blk_key in ("fillet", "chamfer"):
            blk = feat.get(blk_key)
            if isinstance(blk, dict) and blk.get("edges_unavailable"):
                reason = blk.get("edges_unavailable_reason") or "edges_unavailable"
                break
        if reason is None:
            m_blk = feat.get("mirror")
            if isinstance(m_blk, dict) and isinstance(m_blk.get("plane_access_error"), dict):
                reason = m_blk["plane_access_error"].get("code") or "plane_access_error"
        if reason is None:
            e_blk = feat.get("extrude")
            if isinstance(e_blk, dict) and isinstance(e_blk.get("region_anchor_error"), dict):
                reason = e_blk["region_anchor_error"].get("reason") or "region_anchor_error"
        if reason is not None:
            out.append({"name": fname, "type": ftype, "reason": str(reason)})
    return out


def _build_hybrid_failure_enrichment(
    features: dict,
    *,
    read_sketch=None,
    body_count: Optional[int] = None,
) -> dict:
    """Build actionable diagnostics for hybrid BaseBody + native trees when auto-IR fails closed."""
    source_features = features.get("features") if isinstance(features, dict) else []
    if not isinstance(source_features, list):
        source_features = []

    imported_features: list[dict] = []
    for idx, feat in enumerate(source_features):
        if not isinstance(feat, dict):
            continue
        ftype = str(feat.get("type") or "")
        if ftype in _IMPORTED_BODY_TYPES:
            imported_features.append({
                "name": feat.get("name") or "<unnamed>",
                "type": ftype,
                "tree_index": idx,
            })

    missing_anchors = _collect_missing_anchor_features(source_features)
    skeleton = build_partial_ir_skeleton(source_features) if source_features else None
    enrichment: dict = {}

    if imported_features:
        enrichment["imported_features"] = imported_features

    if skeleton and (skeleton.get("mapped_count", 0) > 0 or imported_features):
        enrichment["partial_skeleton"] = {
            "status": skeleton.get("status"),
            "geometric_features_total": skeleton.get("geometric_features_total", 0),
            "mapped_count": skeleton.get("mapped_count", 0),
            "gap_count": skeleton.get("gap_count", 0),
            "coverage_pct": skeleton.get("coverage_pct", 0.0),
            "gaps_by_type": skeleton.get("gaps_by_type") or {},
            "nodes": skeleton.get("nodes") or [],
            "gaps": skeleton.get("gaps") or [],
        }

    if missing_anchors:
        enrichment["missing_anchor_features"] = missing_anchors

    if imported_features and read_sketch is not None:
        try:
            draft_graph = map_thin_graph(
                features,
                read_sketch,
                allow_unconsumed_sketches=True,
                body_count=body_count,
                skip_imported_placeholders=True,
            )
            placeholders = [
                n.get("id")
                for n in (draft_graph.get("nodes") or [])
                if isinstance(n, dict) and n.get("type") == "__PLACEHOLDER_IMPORTED_BODY__"
            ]
            if placeholders:
                enrichment["downstream_ir_draft"] = {
                    "status": "DRAFT_REQUIRES_BASEBODY_REPLACEMENT",
                    "placeholder_node_ids": placeholders,
                    "node_count": len(draft_graph.get("nodes") or []),
                    "graph": draft_graph,
                }
        except ThinIrMappingError as exc:
            enrichment["downstream_ir_draft_error"] = {
                "reason": exc.reason,
                "message": str(exc),
            }
        except Exception as exc:
            enrichment["downstream_ir_draft_error"] = {
                "reason": type(exc).__name__,
                "message": str(exc),
            }

    next_steps: list[str] = []
    if imported_features:
        imp_name = imported_features[0]["name"]
        next_steps.append(
            f'Inspect and featurize the imported body isolated from downstream features: '
            f'analyze_model(analysis_type="feature_map", to_feature="{imp_name}") and '
            f'analyze_model(analysis_type="decompose_25d", to_feature="{imp_name}").'
        )
        if skeleton and skeleton.get("mapped_count", 0) > 0:
            next_steps.append(
                f'SolidWorks FeatureWorks refuses hybrid trees with downstream native features; '
                f'isolate "{imp_name}" into a standalone .SLDPRT (rollback + save_body_as_part) '
                f'before calling recognize_features.'
            )
        next_steps.append(
            f'Always run delete_feature("{imp_name}", dry_run=True) before deleting an imported BaseBody '
            f'— deleting it in place does NOT auto-rebind downstream SolidWorks B-Rep face/edge IDs.'
        )
    if missing_anchors:
        next_steps.append(
            'Recover skipped edge/plane anchors with: '
            'analyze_model(analysis_type="features", name="Fillet,Chamfer", rollback_budget_s=60).'
        )
    if next_steps:
        enrichment["recommended_next_steps"] = next_steps

    return enrichment


def build_auto_ir(
    features: dict,
    read_sketch,
    validate,
    *,
    body_count: Optional[int] = None,
) -> Optional[dict]:
    """Return a complete ir block, or None outside the deterministic mapping slice.

    read_sketch(name) must return the existing analyze_model(sketch) structured payload.
    validate(graph) is the real pycompiler validator supplied by the adapter. Expected mapping,
    read and validation failures produce graph=null plus a machine-readable failure reason.
    """
    if not has_auto_features(features):
        return None
    try:
        graph = map_thin_graph(features, read_sketch, body_count=body_count)
        errors = validate(graph)
        if errors:
            raise ThinIrMappingError(
                "RESOLVER_GAP",
                "generated graph failed IR validation: " + "; ".join(errors),
                partial_nodes=list(graph.get("nodes") or []))
        return _ir_block(graph, "unverified", "rebuild_from_ir + compare_parts")
    except ThinIrMappingError as exc:
        enrichment = _build_hybrid_failure_enrichment(
            features, read_sketch=read_sketch, body_count=body_count,
        )
        return _failed_ir(exc.reason, str(exc), partial_nodes=exc.partial_nodes, enrichment=enrichment or None)
    except (RuntimeError, TypeError, ValueError, KeyError, IndexError) as exc:
        return _failed_ir("RESOLVER_GAP", f"automatic IR source read failed: {exc}")


# Backward-compatible internal name retained for earlier adapter tests and integrations.
build_thin_ir = build_auto_ir


def map_thin_graph(
    features: dict,
    read_sketch,
    *,
    allow_unconsumed_sketches: bool = False,
    body_count: Optional[int] = None,
    skip_imported_placeholders: bool = False,
) -> dict:
    """Map a complete eligible tree or raise; callers must not catch-and-emit partial nodes."""
    source_features = features.get("features") if isinstance(features, dict) else None
    if not isinstance(source_features, list):
        raise ThinIrMappingError("RESOLVER_GAP", "recipe.features.features must be an array")

    # v0.8.9: Pass 0 pre-scan of all ProfileFeature entries so a feature whose parent_sketch is a
    # shared/instanced sketch appearing LATER in the feature tree (e.g. Sketch3<3> / Sketch2<2> on
    # wheel03 & Wheel Cut-Extrude2) resolves cleanly instead of failing single-pass lookup.
    def _sketch_base_name(sn: str) -> str:
        return re.sub(r"<\d+>$", "", sn).strip()

    all_sketches: dict[str, dict] = {}
    all_sketches_base: dict[str, dict] = {}
    all_sketches_3d: dict[str, dict] = {}
    feature_order_index: dict[str, int] = {}
    for sf_idx, sf in enumerate(source_features):
        if not isinstance(sf, dict):
            continue
        sft = sf.get("type")
        sn = sf.get("name") or ""
        if sn and sn not in feature_order_index:
            feature_order_index[sn] = sf_idx
        if sft == "3DProfileFeature" and sn:
            all_sketches_3d[sn] = sf
        elif sft in ("ProfileFeature", "BeltProfileFeature") and isinstance(sf.get("sketch"), dict) and sn:
            if sf["sketch"].get("is_3d"):
                all_sketches_3d[sn] = sf
            else:
                all_sketches[sn] = sf
                bn = _sketch_base_name(sn)
                all_sketches_base.setdefault(bn, sf)

    nodes = []
    feature_name_to_id: dict[str, str] = {}
    unconsumed_sketches: dict[str, dict] = {}
    seen_sketches: dict[str, dict] = {}
    preconsumed_sketches: set[str] = set()

    def _ensure_curve_or_sketch_id(cname: str) -> Optional[str]:
        """Resolve an already-mapped node ID or emit a 2D/3D sketch node on demand."""
        if cname in feature_name_to_id:
            return feature_name_to_id[cname]
        base_cname = _sketch_base_name(cname)
        if base_cname != cname and base_cname in feature_name_to_id:
            return feature_name_to_id[base_cname]
        if cname in all_sketches_3d or base_cname in all_sketches_3d:
            key3 = cname if cname in all_sketches_3d else base_cname
            sk3_feat = all_sketches_3d[key3]
            unconsumed_sketches.pop(key3, None)
            preconsumed_sketches.add(key3)
            sid = "n%d" % (len(nodes) + 1)
            nodes.append(_sketch_3d_node(sk3_feat, sid, read_sketch))
            feature_name_to_id[key3] = sid
            feature_name_to_id[cname] = sid
            return sid
        if cname in unconsumed_sketches:
            sk_feat = unconsumed_sketches.pop(cname)
            sid = "n%d" % (len(nodes) + 1)
            nodes.append(_sketch_node(sk_feat, sid, read_sketch))
            feature_name_to_id[cname] = sid
            return sid
        if cname in seen_sketches or cname in all_sketches:
            sk_feat = seen_sketches.get(cname) or all_sketches[cname]
            preconsumed_sketches.add(cname)
            sid = "n%d" % (len(nodes) + 1)
            nodes.append(_sketch_node(sk_feat, sid, read_sketch))
            feature_name_to_id[cname] = sid
            return sid
        return None
    # v0.9.8: Collect HoleWzd names so absorbed child placement sketches (2D ProfileFeature or
    # 3DProfileFeature with in_folder == hole_name) are not treated as orphan sketches.
    hole_wizard_names: set[str] = set()
    ref_axes_by_name: dict[str, dict[str, Any]] = {}
    for _f in source_features:
        if not isinstance(_f, dict):
            continue
        _fn = _f.get("name")
        if _f.get("type") == "HoleWzd" and isinstance(_fn, str):
            hole_wizard_names.add(_fn)
        if _f.get("type") == "RefAxis" and isinstance(_fn, str) and isinstance(_f.get("ref_axis"), dict):
            ref_axes_by_name[_fn] = _f["ref_axis"]

    dead_ref_names = _find_dead_imported_surface_features(source_features)
    skipped_suppressed_features: list[str] = []
    skipped_dead_reference_features: list[str] = []
    unrecovered: list[dict] = []
    try:
        for feature in source_features:
            if not isinstance(feature, dict):
                raise ThinIrMappingError("RESOLVER_GAP", "feature entry is not an object")
            feature_name = feature.get("name") or "<unnamed>"
            feature_type = feature.get("type") or "<missing>"
            if _is_ignored_feature_type(feature_type):
                continue
            if feature_name in dead_ref_names:
                skipped_dead_reference_features.append(f"{feature_name} ({feature_type})")
                continue
            if feature.get("in_folder") in hole_wizard_names and feature_type in ("ProfileFeature", "3DProfileFeature"):
                continue
            if feature.get("suppressed") is True:
                skipped_suppressed_features.append(f"{feature_name} ({feature_type})")
                continue

            if feature_type in ("ProfileFeature", "BeltProfileFeature"):
                if not isinstance(feature.get("sketch"), dict):
                    raise ThinIrMappingError(
                        "RESOLVER_GAP", f"{feature_name}: {feature_type} has no sketch payload")
                seen_sketches[feature_name] = feature
                if feature_name not in preconsumed_sketches:
                    unconsumed_sketches[feature_name] = feature
                continue

            if feature_type == "3DProfileFeature":
                if feature_name not in preconsumed_sketches:
                    unconsumed_sketches[feature_name] = feature
                continue

            extrude = feature.get("extrude")
            revolve = feature.get("revolve")
            base_flange = feature.get("base_flange")
            helix = feature.get("helix")
            mirror = feature.get("mirror")
            circular_pattern = feature.get("circular_pattern")
            linear_pattern = feature.get("linear_pattern")
            fillet = feature.get("fillet")
            chamfer = feature.get("chamfer")
            shell = feature.get("shell")
            hole_wizard = feature.get("hole_wizard")
            surface_extrude = feature.get("surface_extrude")
            surface_revolve = feature.get("surface_revolve")
            surface_offset = feature.get("surface_offset")
            surface_extend = feature.get("surface_extend")
            projected_curve = feature.get("projected_curve")
            surface_boundary = feature.get("surface_boundary")
            surface_fill = feature.get("surface_fill")
            knit_surface = feature.get("knit_surface")
            thicken = feature.get("thicken")
            ruled_surface = feature.get("ruled_surface")
            delete_body = feature.get("delete_body")
            loft = feature.get("loft")

            if isinstance(extrude, dict) or isinstance(revolve, dict) or isinstance(base_flange, dict) or isinstance(surface_extrude, dict) or isinstance(surface_revolve, dict) or isinstance(helix, dict):
                if isinstance(extrude, dict):
                    consumer = _extrude_node(feature, extrude)
                elif isinstance(revolve, dict):
                    consumer = _revolve_node(feature, revolve)
                elif isinstance(surface_extrude, dict):
                    consumer = _surface_extrude_node(feature, surface_extrude)
                elif isinstance(surface_revolve, dict):
                    consumer = _surface_revolve_node(feature, surface_revolve)
                elif isinstance(helix, dict):
                    consumer = _helix_node(feature, helix)
                else:
                    consumer = _sheet_metal_node(feature, base_flange)

                # v0.8.3 / v0.8.5 / v0.8.9: Resolve parent sketch via explicit parent_sketch first
                # (supports non-adjacent, shared/already-consumed, AND forward-referenced `<N>` sketches
                # like Sketch3<3> appearing after Cut-Extrude2), falling back to most recent unconsumed sketch.
                parent_sk_name = feature.get("parent_sketch")
                if isinstance(parent_sk_name, str) and parent_sk_name in unconsumed_sketches:
                    chosen_sketch = unconsumed_sketches.pop(parent_sk_name)
                elif isinstance(parent_sk_name, str) and parent_sk_name in seen_sketches:
                    chosen_sketch = seen_sketches[parent_sk_name]
                elif isinstance(parent_sk_name, str) and parent_sk_name in all_sketches:
                    chosen_sketch = all_sketches[parent_sk_name]
                    preconsumed_sketches.add(parent_sk_name)
                elif isinstance(parent_sk_name, str) and _sketch_base_name(parent_sk_name) in all_sketches_base:
                    chosen_sketch = all_sketches_base[_sketch_base_name(parent_sk_name)]
                    cname = chosen_sketch.get("name")
                    if cname:
                        preconsumed_sketches.add(cname)
                elif unconsumed_sketches:
                    _, chosen_sketch = unconsumed_sketches.popitem()
                else:
                    raise ThinIrMappingError(
                        "RESOLVER_GAP", f"{feature_name}: no immediately preceding unconsumed profile sketch")
                sketch_id = "n%d" % (len(nodes) + 1)
                if chosen_sketch.get("type") == "3DProfileFeature" or (chosen_sketch.get("sketch") or {}).get("is_3d"):
                    sketch_node = _sketch_3d_node(chosen_sketch, sketch_id, read_sketch)
                else:
                    sketch_node = _sketch_node(chosen_sketch, sketch_id, read_sketch)
                    if isinstance(extrude, dict):
                        _apply_extrude_from_condition(sketch_node, extrude, feature_name)
                nodes.append(sketch_node)
                if chosen_sketch.get("name"):
                    feature_name_to_id[chosen_sketch["name"]] = sketch_id
                cid = "n%d" % (len(nodes) + 1)
                consumer["id"] = cid
                consumer["sketch"] = sketch_id
                if consumer["type"] == "revolve":
                    ax = _revolve_axis(
                        sketch_node,
                        feature_name,
                        revolve_block=revolve,
                        ref_axes_by_name=ref_axes_by_name,
                    )
                    if isinstance(ax, dict) and "datums" in ax:
                        consumer["axis_ref"] = ax
                    elif isinstance(ax, str):
                        consumer["axis_ref"] = ax
                    else:
                        consumer["axis"] = ax
                elif consumer["type"] == "surface_revolve":
                    ax = _revolve_axis(
                        sketch_node,
                        feature_name,
                        revolve_block=surface_revolve,
                        ref_axes_by_name=ref_axes_by_name,
                    )
                    if isinstance(ax, dict) and all(k in ax for k in ("x1", "y1", "x2", "y2")):
                        consumer["axis"] = ax
                nodes.append(consumer)
                feature_name_to_id[feature_name] = cid
                continue

            if isinstance(mirror, dict):
                node = _mirror_node(feature, mirror, feature_name_to_id)
            elif isinstance(circular_pattern, dict):
                node = _circular_pattern_node(feature, circular_pattern, feature_name_to_id)
            elif isinstance(linear_pattern, dict):
                node = _linear_pattern_node(feature, linear_pattern, feature_name_to_id)
            elif isinstance(fillet, dict):
                node = _fillet_node(feature, fillet)
            elif isinstance(chamfer, dict):
                node = _chamfer_node(feature, chamfer)
            elif isinstance(shell, dict):
                node = _shell_node(feature, shell)
            elif isinstance(hole_wizard, dict) or feature_type == "HoleWzd":
                node = _hole_wizard_node(feature, hole_wizard if isinstance(hole_wizard, dict) else {})
            elif isinstance(surface_offset, dict):
                node = _surface_offset_node(feature, surface_offset, feature_name_to_id)
            elif isinstance(surface_extend, dict):
                node = _surface_extend_node(feature, surface_extend, feature_name_to_id)
            elif isinstance(projected_curve, dict):
                node = _projected_curve_node(feature, projected_curve, _ensure_curve_or_sketch_id, feature_name_to_id)
            elif isinstance(surface_boundary, dict):
                node = _surface_boundary_node(feature, surface_boundary, _ensure_curve_or_sketch_id)
            elif isinstance(surface_fill, dict):
                node = _surface_fill_node(feature, surface_fill, _ensure_curve_or_sketch_id)
            elif isinstance(knit_surface, dict):
                node = _knit_surface_node(feature, knit_surface, feature_name_to_id)
            elif isinstance(thicken, dict):
                node = _thicken_node(feature, thicken, feature_name_to_id)
            elif isinstance(ruled_surface, dict):
                node = _ruled_surface_node(feature, ruled_surface, feature_name_to_id)
            elif isinstance(delete_body, dict):
                node = _delete_body_node(feature, delete_body, feature_name_to_id)
            elif isinstance(feature.get("surface_cut"), dict):
                node = _surface_cut_node(feature, feature["surface_cut"], feature_name_to_id)
            elif isinstance(feature.get("trim_surface"), dict):
                _nt = {n["id"]: n.get("type", "") for n in nodes if isinstance(n, dict) and "id" in n}
                node = _trim_surface_node(feature, feature["trim_surface"], feature_name_to_id, _ensure_curve_or_sketch_id, _nt)
            elif isinstance(feature.get("delete_face"), dict):
                node = _delete_face_node(feature, feature["delete_face"])
            elif isinstance(feature.get("split_line"), dict):
                sl_blk = feature["split_line"]
                if not sl_blk.get("face_anchors"):
                    try:
                        fl = features.get("features") or []
                        fi_pos = fl.index(feature)
                        if fi_pos + 1 < len(fl):
                            nxt = fl[fi_pos + 1]
                            if isinstance(nxt, dict) and isinstance(nxt.get("delete_face"), dict) and nxt["delete_face"].get("face_anchors"):
                                sl_blk = dict(sl_blk, face_anchors=nxt["delete_face"]["face_anchors"])
                    except ValueError:
                        pass
                node = _split_line_node(feature, sl_blk, _ensure_curve_or_sketch_id, feature_name_to_id)
            elif isinstance(feature.get("move_face"), dict):
                node = _move_face_node(feature, feature["move_face"])
            elif isinstance(feature.get("var_fillet"), dict):
                node = _var_fillet_node(feature, feature["var_fillet"])
            elif isinstance(loft, dict) and loft.get("is_surface") is True:
                node = _surface_loft_node(feature, loft, _ensure_curve_or_sketch_id, nodes=nodes)
            elif isinstance(loft, dict) and loft.get("is_surface") is not True:
                node = _solid_loft_node(feature, loft, _ensure_curve_or_sketch_id, unrecovered)
            elif isinstance(feature.get("sweep"), dict) and feature["sweep"].get("is_surface") is True:
                node = _surface_sweep_node(feature, feature["sweep"], _ensure_curve_or_sketch_id, feature_order_index=feature_order_index)
            elif isinstance(feature.get("sweep"), dict):
                node = _solid_sweep_node(feature, feature["sweep"], _ensure_curve_or_sketch_id, unrecovered)
            elif isinstance(feature.get("move_copy_body"), dict):
                node = _move_copy_body_node(feature, feature["move_copy_body"], feature_name_to_id)
            elif isinstance(feature.get("rib"), dict):
                node = _rib_node(feature, feature["rib"], _ensure_curve_or_sketch_id)
            elif isinstance(feature.get("planar_surface"), dict) or feature_type == "PlanarSurface":
                node = _surface_planar_node(feature, feature.get("planar_surface") or {}, _ensure_curve_or_sketch_id)
            elif isinstance(feature.get("untrim_surface"), dict) or feature_type == "UnTrimRefSurf":
                node = _untrim_surface_node(feature, feature.get("untrim_surface") or {}, feature_name_to_id)
            elif isinstance(feature.get("draft"), dict) or feature_type == "Draft":
                node = _draft_node(feature, feature.get("draft") or {})
            elif isinstance(feature.get("cosmetic_thread"), dict) or feature_type == "CosmeticThread":
                ct_parent_nm = feature.get("in_folder")
                ct_parent = next(
                    (pf for pf in source_features if isinstance(pf, dict) and pf.get("name") == ct_parent_nm),
                    None,
                ) if ct_parent_nm else None
                if ct_parent is not None and ct_parent.get("type") == "HoleWzd" and isinstance((ct_parent.get("hole_wizard") or {}).get("thread"), dict):
                    continue
                node = _cosmetic_thread_node(feature, feature.get("cosmetic_thread") or {}, parent_feature=ct_parent)
            elif isinstance(feature.get("split_body"), dict) or feature_type == "Split":
                node = _split_body_node(
                    feature,
                    feature.get("split_body") or {},
                    feature_name_to_id,
                    ensure_curve_or_sketch_id=_ensure_curve_or_sketch_id,
                )
            elif isinstance(feature.get("combine"), dict) or feature_type == "CombineBodies":
                node = _combine_node(feature, feature.get("combine") or {}, feature_name_to_id)
            elif isinstance(feature.get("scale"), dict):
                node = _scale_node(feature, feature["scale"], feature_name_to_id, body_count=body_count)
            elif isinstance(feature.get("move_copy_body"), dict) or feature_type == "MoveCopyBody":
                node = _move_copy_body_node(feature, feature.get("move_copy_body") or {}, feature_name_to_id)
            elif feature_type == "CirPattern" and isinstance(feature.get("instances"), int):
                node = _circular_pattern_node(feature, feature, feature_name_to_id)
            elif isinstance(feature.get("curve_pattern"), dict) or feature_type == "CurvePattern":
                node = _curve_pattern_node(feature, feature.get("curve_pattern") or {}, feature_name_to_id, _ensure_curve_or_sketch_id)
            elif skip_imported_placeholders and feature_type in _IMPORTED_BODY_TYPES:
                node = {
                    "type": "__PLACEHOLDER_IMPORTED_BODY__",
                    "source_feature": feature_name,
                    "source_type": feature_type,
                    "action_required": (
                        "Replace this placeholder with parametric base geometry nodes "
                        "before submitting to submit_feature_graph."
                    ),
                }
            else:
                raise ThinIrMappingError(
                    "VOCABULARY_GAP",
                    f"{feature_name} ({feature_type}): unsupported feature in automatic mapping")

            nid = "n%d" % (len(nodes) + 1)
            node["id"] = nid
            nodes.append(node)
            feature_name_to_id[feature_name] = nid

        # v0.12.2 + v0.26.8: Ignore trailing reference-only unconsumed sketches (point-only, construction-only,
        # or <N> derived reference instances like '3D草图1<2>' generated by CircularProfile surface_sweep
        # whose base sketch was already consumed by an earlier feature).
        ignored_sketches: list[str] = []
        blocking_sketches: list[str] = []
        consumed_keys = set(seen_sketches) | set(preconsumed_sketches) | set(feature_name_to_id)
        consumed_bases = {_sketch_base_name(k) for k in consumed_keys}
        consumed_derived_bases = {_sketch_base_name(k) for k in consumed_keys if _sketch_base_name(k) != k}
        for sk_name, sk_feat in unconsumed_sketches.items():
            base_nm = _sketch_base_name(sk_name)
            if (base_nm != sk_name and base_nm in consumed_bases) or (base_nm == sk_name and sk_name in consumed_derived_bases):
                ignored_sketches.append(sk_name)
                continue
            sk_info = sk_feat.get("sketch") or {}
            counts = sk_info.get("counts") or {}
            segs = sk_info.get("segments") or []
            non_point_keys = [k for k, v in counts.items() if k != "point" and isinstance(v, (int, float)) and v > 0]
            has_solid_seg = any(
                isinstance(s, dict)
                and s.get("type") != "point"
                and s.get("kind") != "point"
                and not s.get("construction")
                for s in segs
            )
            if not non_point_keys or (segs and not has_solid_seg):
                ignored_sketches.append(sk_name)
            else:
                blocking_sketches.append(sk_name)

        skipped_unconsumed_sketches: list[str] = []
        if blocking_sketches:
            if allow_unconsumed_sketches:
                skipped_unconsumed_sketches.extend(blocking_sketches)
            else:
                leftover = blocking_sketches[0]
                raise ThinIrMappingError(
                    "VOCABULARY_GAP", f"{leftover}: unconsumed sketch at end of tree")
    except ThinIrMappingError as exc:
        if nodes:
            _tag_helical_near_tangent_snap(nodes)
            if exc.partial_nodes is None:
                exc.partial_nodes = list(nodes)
        raise
    if not nodes:
        raise ThinIrMappingError("VOCABULARY_GAP", "no mappable parametric feature nodes")
    out_graph: dict = {"schema_version": IR_SCHEMA_VERSION, "units": "meters", "auto_generated": True, "nodes": nodes}
    # Auto-snap near-tangent helical sweep cuts so replaying auto-mapped threads never hangs SW.
    _tag_helical_near_tangent_snap(nodes, graph_override=out_graph)
    if ignored_sketches:
        out_graph["ignored_sketches"] = ignored_sketches
    if skipped_suppressed_features:
        out_graph["skipped_suppressed_features"] = skipped_suppressed_features
    if skipped_dead_reference_features:
        out_graph["skipped_dead_reference_features"] = skipped_dead_reference_features
    if unrecovered:
        out_graph["unrecovered_fields"] = unrecovered
    return out_graph


def _tag_helical_near_tangent_snap(nodes: list, graph_override: Optional[dict] = None) -> None:
    try:
        import os as _os
        import sys as _sys

        _comp_dir = _os.path.abspath(_os.path.join(_os.path.dirname(__file__), "..", "..", "compiler", "solidworks"))
        if _comp_dir not in _sys.path:
            _sys.path.insert(0, _comp_dir)
        from pycompiler import ir_schema as _ir_schema

        g = graph_override if graph_override is not None else {"nodes": nodes}
        for _n in nodes:
            if isinstance(_n, dict) and _n.get("type") == "sweep" and _n.get("operation") == "cut":
                if _ir_schema.analyze_helical_sweep_near_tangent(g, _n):
                    _n["near_tangent_policy"] = "snap"
    except Exception:
        pass


def _scale_node(
    feature: dict,
    block: dict,
    feature_name_to_id: dict[str, str],
    *,
    body_count: Optional[int] = None,
) -> dict:
    name = feature.get("name")
    about = str(block.get("type") or "centroid")
    if about not in ("centroid", "origin", "coordinate_system"):
        raise ThinIrMappingError("VOCABULARY_GAP", f"{name}: unsupported scale type {about!r}")
    uniform = block.get("uniform") is not False
    node: dict[str, Any] = {
        "type": "scale",
        "about": about,
        "uniform": uniform,
    }
    if uniform:
        fac = block.get("factor")
        if not isinstance(fac, (int, float)) or isinstance(fac, bool) or not math.isfinite(float(fac)) or float(fac) <= 0.0:
            raise ThinIrMappingError("RESOLVER_GAP", f"{name}: uniform scale requires positive factor (got {fac!r})")
        node["factor"] = float(fac)
    else:
        for k in ("scale_x", "scale_y", "scale_z"):
            v = block.get(k)
            if not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(float(v)) or float(v) <= 0.0:
                raise ThinIrMappingError("RESOLVER_GAP", f"{name}: non-uniform scale requires positive {k} (got {v!r})")
            node[k] = float(v)
    cs = block.get("coordinate_system")
    if isinstance(cs, str) and cs.strip():
        node["coordinate_system"] = cs.strip()
    elif about == "coordinate_system":
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: scale about='coordinate_system' requires coordinate_system name")
    # Preserve explicit single- or multi-body selections; fail closed if any named body cannot
    # map to an earlier IR node unless the document is provably a single-body part with 1 entry.
    raw_bodies = block.get("bodies")
    if isinstance(raw_bodies, list):
        non_empty = [bn.strip() for bn in raw_bodies if isinstance(bn, str) and bn.strip()]
        if non_empty:
            mapped_bodies: list[str] = []
            unmapped_bodies: list[str] = []
            for bn in non_empty:
                nid = feature_name_to_id.get(bn) or feature_name_to_id.get(_strip_body_idx(bn))
                if nid:
                    if nid not in mapped_bodies:
                        mapped_bodies.append(nid)
                else:
                    unmapped_bodies.append(bn)
            if not unmapped_bodies and mapped_bodies:
                node["bodies"] = mapped_bodies
            elif unmapped_bodies and not (body_count == 1 and len(non_empty) == 1):
                raise ThinIrMappingError(
                    "VOCABULARY_GAP",
                    f"{name}: scale references body name(s) {unmapped_bodies} not mapped to earlier IR nodes",
                )
    return node


def _extrude_node(feature: dict, block: dict) -> dict:
    feature_type = feature.get("type")
    eff_type = feature.get("effective_type")
    block_op = block.get("operation")
    if feature_type in ("Extrusion", "ExtruThin") or eff_type == "Boss" or block_op == "boss":
        operation = "boss"
    elif feature_type in ("Cut", "CutThin") or eff_type == "Cut" or block_op == "cut":
        operation = "cut"
    else:
        raise ThinIrMappingError(
            "VOCABULARY_GAP",
            f"{feature.get('name')} ({feature_type}): extrude operation is not established")
    end = block.get("end", "blind")
    if end == "through_next":
        end = "up_to_next"
    if end not in ("blind", "through_all", "mid_plane", "up_to_next", "through_all_both"):
        if end == "up_to_surface":
            up_to_face = block.get("up_to_face")
            if isinstance(up_to_face, dict) and isinstance(up_to_face.get("near"), list) and len(up_to_face["near"]) == 3:
                pass
            else:
                raise ThinIrMappingError(
                    "RESOLVER_GAP",
                    f"{feature.get('name')}: end={end!r} needs a target reference not present in this slice")
        elif end == "offset_from_surface":
            up_to_face = block.get("up_to_face")
            off_d = block.get("offset_distance")
            if (
                isinstance(up_to_face, dict)
                and isinstance(up_to_face.get("near"), list) and len(up_to_face["near"]) == 3
                and isinstance(off_d, (int, float)) and off_d > 0
            ):
                pass
            else:
                raise ThinIrMappingError(
                    "RESOLVER_GAP",
                    f"{feature.get('name')}: end='offset_from_surface' needs up_to_face anchor and positive offset_distance")
        elif end in ("up_to_body", "up_to_vertex"):
            raise ThinIrMappingError(
                "RESOLVER_GAP",
                f"{feature.get('name')}: end={end!r} needs a target reference not present in this slice")
        else:
            raise ThinIrMappingError(
                "UNSUPPORTED_END_CONDITION",
                f"{feature.get('name')}: unsupported end condition {end!r} (native={block.get('end_native')})")
    node = {"type": "extrude", "operation": operation, "end": end}
    if end in ("up_to_surface", "offset_from_surface"):
        node["up_to"] = {"face": copy.deepcopy(block["up_to_face"])}
    if end == "offset_from_surface":
        node["offset_distance"] = float(block["offset_distance"])
    if end in ("blind", "mid_plane"):
        if "depth" in block and isinstance(block["depth"], (int, float)) and block["depth"] > 0:
            node["depth"] = block["depth"]
        else:
            # v0.8.6: Fallback for older artifacts / mid_plane extrudes lacking block.depth.
            # Match ONLY 'D1@<FeatureName>' (or 'D1@<FeatureName>@...') so we never grab a sketch D1 like D1@Sketch16.
            fname = feature.get("name") or ""
            dims = feature.get("dimensions")
            if fname and isinstance(dims, list):
                prefix_exact = f"D1@{fname}"
                for d in dims:
                    if not isinstance(d, dict):
                        continue
                    dn = str(d.get("name") or "")
                    dv = d.get("value_si") if "value_si" in d else d.get("value")
                    if (dn == prefix_exact or dn.startswith(prefix_exact + "@")) and isinstance(dv, (int, float)) and dv > 0:
                        node["depth"] = float(dv)
                        break
    if "reversed" in block and end not in ("mid_plane", "through_all_both"):
        # Preserve explicit false on directional extrudes (lowering disables cut-direction recovery);
        # omit on symmetric/bidirectional ends so rebuild_from_ir does not emit DIRECTION_CONFLICT_IGNORED.
        node["reversed"] = block["reversed"] is True
    if block.get("flip_side_to_cut") is True:
        node["flip_side_to_cut"] = True
    if isinstance(block.get("draft_angle"), (int, float)) and block["draft_angle"] > 0:
        node["draft_angle"] = block["draft_angle"]
        node["draft_outward"] = block.get("draft_outward") is True
    if isinstance(block.get("depth2"), (int, float)) and block["depth2"] > 0:
        node["depth2"] = block["depth2"]
    if block.get("merge_result") is False:
        node["merge_result"] = False
    if block.get("offset_reverse") is True:
        node["offset_reverse"] = True
    if block.get("translate_surface") is True:
        node["translate_surface"] = True
    if block.get("from_type") == "offset":
        foff = block.get("from_offset")
        if not isinstance(foff, (int, float)) or isinstance(foff, bool) or abs(float(foff)) <= 1e-9:
            raise ThinIrMappingError(
                "RESOLVER_GAP",
                f"{feature.get('name')}: from_type='offset' lacks non-zero from_offset",
            )
        foff_f = float(foff)
        foff_rev = block.get("from_offset_reverse") is True
        if foff_f < 0.0:
            foff_f = abs(foff_f)
            foff_rev = not foff_rev
        node["from_offset"] = foff_f
        if foff_rev:
            node["from_offset_reverse"] = True
    reg_anchors = block.get("region_anchors")
    reg_indices = block.get("region_indices")
    contour_count = block.get("contour_count")
    anchor_err = block.get("region_anchor_error")
    if isinstance(anchor_err, dict):
        reason_detail = anchor_err.get("reason") or "region anchor extraction failed"
        raise ThinIrMappingError(
            "anchor_unresolved",
            f"{feature.get('name')}: anchor_unresolved — {reason_detail}")
    matched_count = (
        len(reg_anchors) if isinstance(reg_anchors, list) and reg_anchors
        else (len(reg_indices) if isinstance(reg_indices, list) and reg_indices else 0)
    )
    if isinstance(contour_count, int) and contour_count > 0 and matched_count != contour_count:
        raise ThinIrMappingError(
            "anchor_unresolved",
            f"{feature.get('name')}: anchor_unresolved — contour_count={contour_count} but complete "
            f"region_anchors/indices not available (matched_count={matched_count}); refusing whole-sketch fallback")
    if isinstance(reg_anchors, list) and reg_anchors:
        node["region_anchors"] = copy.deepcopy(reg_anchors)
    else:
        if (
            isinstance(reg_indices, list)
            and reg_indices
            and all(isinstance(i, int) and not isinstance(i, bool) and i >= 0 for i in reg_indices)
        ):
            node["region_indices"] = [int(i) for i in reg_indices]
    node.update(_thin_fields(feature, block))
    return node


def _revolve_node(feature: dict, block: dict) -> dict:
    name = feature.get("name")
    revolve_type = block.get("revolve_type", "one_direction")
    if revolve_type not in ("one_direction", "mid_plane", "two_direction"):
        raise ThinIrMappingError(
            "VOCABULARY_GAP",
            f"{name}: unsupported revolve_type={revolve_type!r}")
    operation = block.get("operation")
    if operation not in ("boss", "cut") or "angle" not in block:
        raise ThinIrMappingError(
            "RESOLVER_GAP", f"{name}: normalized revolve operation and angle are required")
    node = {"type": "revolve", "operation": operation, "angle": block["angle"]}
    if revolve_type != "one_direction":
        node["revolve_type"] = revolve_type
    if revolve_type == "two_direction":
        if "angle2" not in block or not isinstance(block["angle2"], (int, float)) or block["angle2"] <= 0:
            raise ThinIrMappingError(
                "RESOLVER_GAP", f"{name}: two_direction revolve requires positive angle2")
        node["angle2"] = block["angle2"]
    # Always carry the explicit direction boolean (relative to the sketch normal / revolve axis
    # orientation; false means FeatureRevolve2 default direction, not "unspecified").
    node["reversed"] = block.get("reversed") is True
    if block.get("merge_result") is False:
        node["merge_result"] = False
    node.update(_thin_fields(feature, block))
    return node


def _sheet_metal_node(feature: dict, block: dict) -> dict:
    name = feature.get("name")
    thickness = block.get("thickness")
    if not isinstance(thickness, (int, float)) or thickness <= 0:
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: base_flange requires positive thickness")
    node = {"type": "sheet_metal", "thickness": thickness}
    if isinstance(block.get("bend_radius"), (int, float)) and block["bend_radius"] > 0:
        node["bend_radius"] = block["bend_radius"]
    if isinstance(block.get("k_factor"), (int, float)) and 0 < block["k_factor"] < 1:
        node["k_factor"] = block["k_factor"]
    if block.get("reverse_thickness") is True:
        node["reverse_thickness"] = True
    if block.get("symmetric_thickness") is True:
        node["symmetric_thickness"] = True
    return node


def _mirror_node(feature: dict, block: dict, feature_name_to_id: dict[str, str]) -> dict:
    name = feature.get("name")
    plane_raw = block.get("plane")
    datum = _DATUMS.get(plane_raw) if isinstance(plane_raw, str) else None
    plane_ref = _DATUMS.get(block.get("plane_ref")) if isinstance(block.get("plane_ref"), str) else None
    plane_face = block.get("plane_face")
    if datum is not None:
        plane_spec = {"datum": datum}
    elif plane_ref is not None:
        plane_spec = {"datum": plane_ref}
        poff = block.get("plane_offset")
        if isinstance(poff, (int, float)) and abs(float(poff)) > 1e-9:
            plane_spec["offset"] = float(poff)
    elif isinstance(block.get("plane_frame"), dict) and all(
        isinstance(block["plane_frame"].get(k), list) and len(block["plane_frame"][k]) >= 3
        for k in ("origin", "xdir", "ydir")
    ):
        pf = block["plane_frame"]
        plane_spec = {
            "frame": {
                "origin": [float(v) for v in pf["origin"][:3]],
                "xdir": [float(v) for v in pf["xdir"][:3]],
                "ydir": [float(v) for v in pf["ydir"][:3]],
            }
        }
    elif isinstance(plane_raw, str) and plane_raw in feature_name_to_id:
        plane_spec = {"ref_plane": feature_name_to_id[plane_raw]}
    elif isinstance(plane_face, dict) and isinstance(plane_face.get("near"), list) and len(plane_face["near"]) == 3:
        plane_spec = {"face": copy.deepcopy(plane_face)}
    else:
        pae = block.get("plane_access_error")
        if isinstance(pae, dict) and pae.get("code") == "rollback_budget_skipped":
            raise ThinIrMappingError(
                "RECIPE_DEGRADED_ROLLBACK_SKIPPED",
                f"{name}: mirror plane unreadable because AccessSelections was skipped by rollback-budget guard; retry with smaller feature page limit")
        raise ThinIrMappingError(
            "RESOLVER_GAP",
            f"{name}: mirror requires canonical datum plane or plane_face anchor (got {plane_raw!r})")
    seed_names = block.get("features")
    if block.get("mirror_bodies") is True and (not isinstance(seed_names, list) or not seed_names):
        bnames = block.get("body_names")
        bcount = block.get("body_count")
        is_surf = block.get("is_surface_body") is True
        extra_m = {"knit_surfaces": True} if block.get("knit_surfaces") is True else {}
        if isinstance(bnames, list) and bnames and all(isinstance(b, str) and b.strip() for b in bnames):
            mapped_bodies = [feature_name_to_id.get(_strip_body_idx(b.strip()), feature_name_to_id.get(b.strip(), b.strip())) for b in bnames]
            # v0.26.8: Sheet/surface body mirrors must emit IR 'mirror_body' with mapped node IDs
            # (never solid-index bodies=[0], which fails with 'part has 0 solid bodies' on SW2024/SW2026).
            if is_surf:
                return {"type": "mirror_body", "plane": plane_spec, "bodies": mapped_bodies, **extra_m}
            if bcount == 1:
                return {"type": "mirror", "plane": plane_spec, "bodies": [0], **extra_m}
            return {"type": "mirror", "plane": plane_spec, "bodies": mapped_bodies, **extra_m}
        if bcount == 1 and not is_surf:
            return {"type": "mirror", "plane": plane_spec, "bodies": [0], **extra_m}
        raise ThinIrMappingError(
            "RESOLVER_GAP",
            f"{name}: mirror_bodies requires explicit body_names (got body_count={bcount!r}); refusing to guess bodies=[0]")
    if not isinstance(seed_names, list) or not seed_names:
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: mirror requires non-empty features list")
    mapped_ids = []
    for sn in seed_names:
        nid = feature_name_to_id.get(sn)
        if not nid:
            raise ThinIrMappingError(
                "RESOLVER_GAP", f"{name}: mirrored seed feature {sn!r} was not mapped to an earlier node")
        mapped_ids.append(nid)
    mnode = {"type": "mirror", "plane": plane_spec, "features": mapped_ids}
    if block.get("geometry_pattern") is True:
        mnode["geometry_pattern"] = True
    return mnode


def _circular_pattern_node(feature: dict, block: dict, feature_name_to_id: dict[str, str]) -> dict:
    name = feature.get("name")
    count = block.get("count") if isinstance(block.get("count"), int) else block.get("instances")
    angle_deg = block.get("angle_deg") if isinstance(block.get("angle_deg"), (int, float)) else block.get("total_angle_deg")
    axis_datums = block.get("axis_datums")
    seed_names = block.get("features")
    body_names = block.get("body_names")
    if not isinstance(count, int) or count < 2:
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: circular_pattern requires integer count >= 2")
    if isinstance(angle_deg, (int, float)) and not isinstance(angle_deg, bool) and 360.0 < float(angle_deg) <= 360.0 + 1e-6:
        angle_deg = 360.0
    if not isinstance(angle_deg, (int, float)) or isinstance(angle_deg, bool) or angle_deg <= 0 or angle_deg > 360:
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: circular_pattern requires angle_deg in (0, 360]")
    # v0.26.13: Body circular pattern around an arbitrary/off-origin axis (e.g. PS5 D-pad 4-way buttons):
    # lower directly to move_copy_body(copy=True, num_copies=count-1, rot_origin=..., rot_deg=...).
    if isinstance(body_names, list) and body_names and not (isinstance(seed_names, list) and seed_names):
        mapped_bodies = []
        for bn in body_names:
            if not isinstance(bn, str) or not bn.strip():
                continue
            b_clean = _strip_body_idx(bn.strip())
            nid = feature_name_to_id.get(b_clean) or feature_name_to_id.get(bn.strip())
            if nid:
                mapped_bodies.append(nid)
        ax_dir = block.get("axis_dir")
        ax_orig = block.get("axis_origin") or [0.0, 0.0, 0.0]
        if mapped_bodies and isinstance(ax_dir, list) and len(ax_dir) >= 3:
            eq = block.get("equal_spacing", True) is True
            step_deg = (float(angle_deg) / float(count)) if eq else float(angle_deg)
            dx, dy, dz = float(ax_dir[0]), float(ax_dir[1]), float(ax_dir[2])
            dl = (dx * dx + dy * dy + dz * dz) ** 0.5 or 1.0
            return {
                "type": "move_copy_body",
                "bodies": mapped_bodies,
                "copy": True,
                "num_copies": count - 1,
                "rot_origin": [float(ax_orig[0]), float(ax_orig[1]), float(ax_orig[2])],
                "rot_deg": [round(step_deg * dx / dl, 6), round(step_deg * dy / dl, 6), round(step_deg * dz / dl, 6)],
            }
    if not isinstance(axis_datums, list) or len(axis_datums) != 2:
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: circular_pattern requires principal axis_datums")
    if not isinstance(seed_names, list) or not seed_names:
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: circular_pattern requires non-empty features list")
    mapped_ids = []
    for sn in seed_names:
        nid = feature_name_to_id.get(sn)
        if not nid:
            raise ThinIrMappingError(
                "RESOLVER_GAP", f"{name}: patterned seed feature {sn!r} was not mapped to an earlier node")
        mapped_ids.append(nid)
    node = {
        "type": "circular_pattern",
        "axis": {"datums": list(axis_datums)},
        "count": count,
        "angle_deg": float(angle_deg),
        "equal_spacing": block.get("equal_spacing", True) is True,
    }
    if len(mapped_ids) == 1:
        node["feature"] = mapped_ids[0]
    else:
        node["features"] = mapped_ids
    if block.get("geometry_pattern") is True:
        node["geometry_pattern"] = True
    return node


def _curve_pattern_node(
    feature: dict,
    block: dict,
    feature_name_to_id: dict[str, str],
    ensure_curve_or_sketch_id,
) -> dict:
    """Map CurvePattern (ICurveDrivenPatternFeatureData) -> IR curve_pattern node (M2)."""
    name = feature.get("name")
    count = block.get("count") if isinstance(block.get("count"), int) else feature.get("instances")
    if not isinstance(count, int) or isinstance(count, bool) or count < 2:
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: curve_pattern requires integer count >= 2")
    curve_name = block.get("curve")
    if not isinstance(curve_name, str) or not curve_name.strip():
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: curve_pattern requires driving curve name")
    curve_id = feature_name_to_id.get(curve_name) or ensure_curve_or_sketch_id(curve_name)
    if not curve_id:
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: curve_pattern curve {curve_name!r} could not be resolved")
    seed_names = block.get("features")
    body_names = block.get("body_names")
    use_bodies = (
        isinstance(body_names, list)
        and bool(body_names)
        and (block.get("body_pattern") is True or not (isinstance(seed_names, list) and seed_names))
    )
    mapped_bodies: list[str] = []
    mapped_ids: list[str] = []
    if use_bodies:
        for bn in body_names:
            if not isinstance(bn, str) or not bn.strip():
                raise ThinIrMappingError("RESOLVER_GAP", f"{name}: curve_pattern contains invalid body name {bn!r}")
            b_clean = _strip_body_idx(bn.strip())
            nid = feature_name_to_id.get(b_clean) or feature_name_to_id.get(bn.strip())
            if not nid:
                raise ThinIrMappingError(
                    "RESOLVER_GAP", f"{name}: curve_pattern body {bn!r} was not mapped to an earlier node")
            mapped_bodies.append(nid)
        if not mapped_bodies:
            raise ThinIrMappingError("RESOLVER_GAP", f"{name}: curve_pattern requires non-empty bodies list")
    else:
        if not isinstance(seed_names, list) or not seed_names:
            raise ThinIrMappingError("RESOLVER_GAP", f"{name}: curve_pattern requires non-empty features list")
        for sn in seed_names:
            nid = feature_name_to_id.get(sn)
            if not nid:
                raise ThinIrMappingError(
                    "RESOLVER_GAP", f"{name}: curve_pattern seed feature {sn!r} was not mapped to an earlier node")
            mapped_ids.append(nid)
    eq = block.get("equal_spacing") is True
    node: dict[str, Any] = {
        "type": "curve_pattern",
        "curve": curve_id,
        "count": count,
        "equal_spacing": eq,
    }
    spacing = block.get("spacing")
    if isinstance(spacing, (int, float)) and not isinstance(spacing, bool) and float(spacing) > 0:
        if not (eq and float(spacing) <= 1e-7):
            node["spacing"] = float(spacing)
    elif not eq:
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: curve_pattern with equal_spacing=false requires positive spacing")
    if use_bodies:
        node["bodies"] = mapped_bodies
    elif len(mapped_ids) == 1:
        node["feature"] = mapped_ids[0]
    else:
        node["features"] = mapped_ids
    for bkey in ("tangent_to_curve", "align_to_curve", "offset_curve", "flip", "geometry_pattern"):
        if bkey in block and isinstance(block.get(bkey), bool):
            if block[bkey] is True:
                node[bkey] = True
    return node


def _linear_pattern_node(feature: dict, block: dict, feature_name_to_id: dict[str, str]) -> dict:
    name = feature.get("name")
    count = block.get("count")
    spacing = block.get("spacing")
    direction = block.get("direction")
    seed_names = block.get("features")
    if not isinstance(count, int) or isinstance(count, bool) or count < 2:
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: linear_pattern requires integer count >= 2")
    if not isinstance(spacing, (int, float)) or isinstance(spacing, bool) or spacing <= 0:
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: linear_pattern requires positive spacing")
    flip = block.get("flip") is True
    dvec_raw = block.get("direction_vec")
    if dvec_raw is not None:
        # C# direction_vec is already the EFFECTIVE model-space unit vector (includes reverse /
        # negative axis). Do NOT apply block["flip"] on top of it.
        if not _is_valid_3d_point(dvec_raw):
            raise ThinIrMappingError(
                "VOCABULARY_GAP", f"{name}: linear_pattern direction_vec must be 3 finite numbers (got {dvec_raw!r})")
        dx, dy, dz = (float(dvec_raw[0]), float(dvec_raw[1]), float(dvec_raw[2]))
        norm = math.sqrt(dx * dx + dy * dy + dz * dz)
        if norm <= 1e-12:
            raise ThinIrMappingError(
                "VOCABULARY_GAP", f"{name}: linear_pattern direction_vec has zero magnitude {dvec_raw!r}")
        ux, uy, uz = dx / norm, dy / norm, dz / norm
        principal = None
        pflip = False
        for idx, val in enumerate((ux, uy, uz)):
            others = [abs(ux), abs(uy), abs(uz)]
            others.pop(idx)
            if abs(val) >= 0.999 and others[0] <= 0.01 and others[1] <= 0.01:
                principal = "xyz"[idx]
                pflip = val < 0
                break
        if principal is None:
            raise ThinIrMappingError(
                "VOCABULARY_GAP",
                f"{name}: linear_pattern non-principal unit direction vector {ux, uy, uz} "
                f"(components=({ux:.12g}, {uy:.12g}, {uz:.12g})) is not supported by canonical x/y/z IR; "
                "refusing to silently snap to a principal axis")
        direction = principal
        flip = pflip
    elif direction not in ("x", "y", "z"):
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: linear_pattern requires principal direction x/y/z (got {direction!r})")
    if not isinstance(seed_names, list) or not seed_names:
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: linear_pattern requires non-empty features list")
    mapped_ids = []
    for sn in seed_names:
        nid = feature_name_to_id.get(sn)
        if not nid:
            raise ThinIrMappingError(
                "RESOLVER_GAP", f"{name}: patterned seed feature {sn!r} was not mapped to an earlier node")
        mapped_ids.append(nid)
    node = {
        "type": "linear_pattern",
        "direction": direction,
        "spacing": float(spacing),
        "count": count,
    }
    if len(mapped_ids) == 1:
        node["feature"] = mapped_ids[0]
    else:
        node["features"] = mapped_ids
    if flip:
        node["flip"] = True
    return node


def _move_copy_body_node(feature: dict, block: dict, feature_name_to_id: dict[str, str]) -> dict:
    """Map MoveCopyBody (IMoveCopyBodyFeatureData) -> IR move_copy_body node.

    Supported replay slice: pure translation (transform_type=1) and single-axis rotation
    (transform_type=2, rotate radians + rot_origin in meters), with copy flag preserving source
    body (copy=True) or moving it in place (copy=False). Multi-axis rotation fails closed.
    """
    name = feature.get("name")
    bodies = block.get("bodies")
    if not isinstance(bodies, list) or not bodies:
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: move_copy_body requires non-empty bodies list")
    body_sources = block.get("body_sources") or {}
    if not isinstance(body_sources, dict):
        body_sources = {}
    body_ids: list[str] = []
    for bn in bodies:
        if not isinstance(bn, str) or not bn:
            raise ThinIrMappingError("RESOLVER_GAP", f"{name}: move_copy_body body name must be a non-empty string")
        nid = feature_name_to_id.get(bn) or feature_name_to_id.get(_strip_body_idx(bn))
        if not nid:
            src_feat = body_sources.get(bn)
            if isinstance(src_feat, str) and src_feat:
                nid = feature_name_to_id.get(src_feat) or feature_name_to_id.get(_strip_body_idx(src_feat))
        if not nid:
            raise ThinIrMappingError(
                "RESOLVER_GAP",
                f"{name}: move_copy_body target body {bn!r} could not be resolved to an earlier mapped body feature")
        if nid not in body_ids:
            body_ids.append(nid)

    tt = block.get("transform_type")
    xyz = block.get("transform_xyz")
    if not _is_valid_3d_point(xyz):
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: move_copy_body transform_xyz must be [x,y,z] finite numbers")
    ro = block.get("rot_origin")
    if ro is None:
        ro = [0.0, 0.0, 0.0]
    if not _is_valid_3d_point(ro):
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: move_copy_body rot_origin must be [x,y,z] finite numbers")

    node: dict[str, Any] = {
        "type": "move_copy_body",
        "bodies": body_ids,
        "copy": block.get("copy") is True,
    }
    nc = block.get("num_copies")
    if isinstance(nc, int) and not isinstance(nc, bool) and nc >= 1:
        node["num_copies"] = nc

    if tt == 2:
        rot = [float(v) for v in xyz]
        nonzero_axes = sum(1 for v in rot if abs(v) > 1e-9)
        if nonzero_axes > 1:
            raise ThinIrMappingError(
                "VOCABULARY_GAP",
                f"{name}: move_copy_body multi-axis rotation {rot!r} (rad) is not supported by single-axis replay")
        node["rotate"] = rot
        node["rot_origin"] = [float(v) for v in ro]
    elif tt in (0, 1, None):
        node["translate"] = [float(v) for v in xyz]
    else:
        raise ThinIrMappingError(
            "VOCABULARY_GAP", f"{name}: move_copy_body unsupported transform_type {tt!r}")
    return node


def _is_valid_3d_point(pt) -> bool:
    return (
        isinstance(pt, list)
        and len(pt) == 3
        and all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)) for v in pt)
    )


def _is_zero_origin(pt) -> bool:
    if not _is_valid_3d_point(pt):
        return False
    return math.sqrt(float(pt[0]) ** 2 + float(pt[1]) ** 2 + float(pt[2]) ** 2) <= 1e-12


def _build_edge_anchors(feature: dict, block: dict, kind_label: str) -> tuple[list[dict], list[str]]:
    """Build edge anchors for fillet/chamfer without silently dropping edges or emitting fake [0,0,0] (S1 / v0.17.5).

    When an edge lacks a valid 3D midpoint, carries an unverified [0,0,0] placeholder,
    or fewer edges were extracted than block.edge_count, emit explicit anchor_unresolved=true
    entries carrying failure reason and candidate metadata.
    """
    raw_edges = block.get("edges")
    expected_count = block.get("edge_count")
    has_expected = isinstance(expected_count, int) and not isinstance(expected_count, bool) and expected_count > 0
    anchors: list[dict] = []
    unresolved_reasons: list[str] = []

    if not isinstance(raw_edges, list) or not raw_edges:
        entry: dict = {
            "anchor_unresolved": True,
            "reason": "missing_edge_anchors",
            "expected_edge_count": expected_count if has_expected else None,
            "extracted_edge_count": 0,
            "candidates": copy.deepcopy(block.get("candidates") or []),
        }
        anchors.append(entry)
        unresolved_reasons.append(f"{kind_label}: missing_edge_anchors (expected={expected_count}, extracted=0)")
        return anchors, unresolved_reasons

    for idx, e in enumerate(raw_edges):
        if isinstance(e, dict) and _is_valid_3d_point(e.get("mid")):
            mid = [float(v) for v in e["mid"]]
            is_zero = _is_zero_origin(mid)
            if not is_zero or e.get("origin_anchor_verified") is True:
                anc: dict = {"near": mid}
                if isinstance(e.get("kind"), str) and e["kind"]:
                    anc["kind"] = e["kind"]
                if isinstance(e.get("length"), (int, float)) and not isinstance(e.get("length"), bool) and e["length"] > 0:
                    anc["length"] = e["length"]
                if isinstance(e.get("radius"), (int, float)) and not isinstance(e.get("radius"), bool) and e["radius"] > 0:
                    anc["radius"] = e["radius"]
                if e.get("origin_anchor_verified") is True:
                    anc["origin_anchor_verified"] = True
                anchors.append(anc)
                continue
            reason = "zero_origin_anchor"
        else:
            reason = "missing_or_invalid_mid"

        cand_info = {}
        if isinstance(e, dict):
            for ck in ("kind", "length", "radius", "start", "end"):
                if e.get(ck) is not None:
                    cand_info[ck] = copy.deepcopy(e[ck])
            if e.get("mid") is not None:
                cand_info["raw_mid"] = copy.deepcopy(e["mid"])
        candidates = copy.deepcopy(e.get("candidates")) if isinstance(e, dict) and isinstance(e.get("candidates"), list) else []
        if cand_info:
            candidates.append(cand_info)
        anchors.append({
            "anchor_unresolved": True,
            "reason": reason,
            "edge_index": idx,
            "candidates": candidates,
        })
        unresolved_reasons.append(f"{kind_label}.edges[{idx}]: {reason}")

    if has_expected and len(raw_edges) < expected_count:
        missing_count = expected_count - len(raw_edges)
        anchors.append({
            "anchor_unresolved": True,
            "reason": "edge_count_mismatch",
            "expected_edge_count": expected_count,
            "extracted_edge_count": len(raw_edges),
            "missing_edge_count": missing_count,
            "candidates": copy.deepcopy(block.get("candidates") or []),
        })
        unresolved_reasons.append(
            f"{kind_label}: edge_count_mismatch (expected={expected_count}, extracted={len(raw_edges)}, missing={missing_count})"
        )

    return anchors, unresolved_reasons


def _fillet_node(feature: dict, block: dict) -> dict:
    name = feature.get("name")
    # v0.9.7: Full-round fillet (fillet_type=3, radius=0.0) uses 3 face sets instead of radius + edges.
    if block.get("fillet_type") == 3:
        fs1, fs2, fs3 = block.get("face_set1"), block.get("face_set2"), block.get("face_set3")
        if all(isinstance(fs, list) and fs for fs in (fs1, fs2, fs3)):
            node = {
                "type": "fillet",
                "mode": "full_round",
                "face_sets": [copy.deepcopy(fs1), copy.deepcopy(fs2), copy.deepcopy(fs3)],
            }
            if block.get("propagate_tangent") is False:
                node["propagate_tangent"] = False
            if block.get("keep_features") is False:
                node["keep_features"] = False
            return node
        raise ThinIrMappingError(
            "RESOLVER_GAP",
            f"{name}: full_round fillet (fillet_type=3) requires face_set1/face_set2/face_set3 anchors (re-run save_analysis with v0.9.7+)")
    # v0.26.10: Face fillet (fillet_type=2) uses 1 or 2 face sets + positive radius.
    if block.get("fillet_type") == 2:
        radius_f = block.get("radius")
        if isinstance(radius_f, (int, float)) and radius_f > 0:
            fs1, fs2 = block.get("face_set1"), block.get("face_set2")
            if isinstance(fs1, list) and fs1 and isinstance(fs2, list) and fs2:
                fsets = [copy.deepcopy(fs1), copy.deepcopy(fs2)]
            elif isinstance(block.get("faces"), list) and block["faces"]:
                fsets = [copy.deepcopy(block["faces"])]
            else:
                fsets = None
            if fsets:
                node = {
                    "type": "fillet",
                    "mode": "face",
                    "radius": float(radius_f),
                    "face_sets": fsets,
                }
                if block.get("propagate_tangent") is False:
                    node["propagate_tangent"] = False
                if block.get("keep_features") is False:
                    node["keep_features"] = False
                return node
    radius = block.get("radius")
    if not isinstance(radius, (int, float)) or radius <= 0:
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: fillet requires positive radius")
    anchors, unresolved_reasons = _build_edge_anchors(feature, block, "fillet")
    node = {"type": "fillet", "radius": radius, "edges": anchors}
    if unresolved_reasons:
        node["anchor_unresolved"] = True
        node["anchor_unresolved_reason"] = "; ".join(unresolved_reasons)
    if block.get("propagate_tangent") is False:
        node["propagate_tangent"] = False
    if block.get("keep_features") is False:
        node["keep_features"] = False
    ct = block.get("conic_type")
    if isinstance(ct, int) and not isinstance(ct, bool) and ct in (1, 2, 3):
        node["conic_type"] = ct
        rho = block.get("conic_rho")
        if not isinstance(rho, (int, float)):
            # Fallback to D3 / D3@<FeatureName> dimension when conic_rho wasn't pre-populated.
            for dim in (feature.get("dimensions") or []):
                if not isinstance(dim, dict):
                    continue
                dn = str(dim.get("name") or "")
                if dn.upper() == "D3" or dn.upper().startswith("D3@"):
                    val = dim.get("value_si") if "value_si" in dim else dim.get("value")
                    if isinstance(val, (int, float)):
                        rho = float(val)
                        break
        if isinstance(rho, (int, float)):
            if (ct == 1 and 0.0 < float(rho) < 1.0) or (ct == 2 and float(rho) > 0.0):
                node["conic_rho"] = float(rho)
        if ct in (1, 2) and "conic_rho" not in node:
            raise ThinIrMappingError(
                "RESOLVER_GAP", f"{name}: fillet conic_type={ct} requires valid conic_rho (or D3 dimension)")
    return node


def _chamfer_node(feature: dict, block: dict) -> dict:
    name = feature.get("name")
    ctype = block.get("chamfer_type", "distance_angle")
    dist = block.get("distance")
    if not isinstance(dist, (int, float)) or dist <= 0:
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: chamfer requires positive distance")
    anchors, unresolved_reasons = _build_edge_anchors(feature, block, "chamfer")
    node = {"type": "chamfer", "chamfer_type": ctype, "distance": dist, "edges": anchors}
    if unresolved_reasons:
        node["anchor_unresolved"] = True
        node["anchor_unresolved_reason"] = "; ".join(unresolved_reasons)
    if ctype == "distance_distance":
        d2 = block.get("distance2")
        if not isinstance(d2, (int, float)) or d2 <= 0:
            raise ThinIrMappingError("RESOLVER_GAP", f"{name}: distance_distance chamfer requires positive distance2")
        node["distance2"] = d2
    elif isinstance(block.get("angle"), (int, float)) and block["angle"] > 0:
        node["angle"] = block["angle"]
    if block.get("flip") is True:
        node["flip"] = True
    if block.get("propagate_tangent") is False:
        node["propagate_tangent"] = False
    if block.get("keep_features") is True:
        node["keep_features"] = True
    return node


def _hole_wizard_node(feature: dict, block: dict) -> dict:
    """v0.9.8: Map simple 2D-plane HoleWzd features to IR 'hole' nodes; fail closed on 3D/complex holes."""
    name = feature.get("name")
    if not block:
        raise ThinIrMappingError(
            "RESOLVER_GAP",
            f"{name}: HoleWzd lacks hole_wizard metadata (re-run save_analysis with v0.9.8+)")
    htype = block.get("hole_type")
    if htype != "hole":
        raise ThinIrMappingError(
            "VOCABULARY_GAP",
            f"{name}: HoleWzd hole_type={htype!r} is outside automatic IR hole mapping (only simple/dowel 'hole' supported)")
    pts = block.get("points")
    if not isinstance(pts, list) or len(pts) != 1 or not isinstance(pts[0], list) or len(pts[0]) != 3:
        raise ThinIrMappingError(
            "RESOLVER_GAP",
            f"{name}: HoleWzd automatic IR requires exactly 1 placement point (got {len(pts) if isinstance(pts, list) else 0})")
    dia = block.get("diameter")
    if not isinstance(dia, (int, float)) or dia <= 0:
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: HoleWzd requires positive diameter")
    if block.get("placement_is_3d") is True:
        axis = block.get("axis")
        if isinstance(axis, list) and len(axis) == 3 and any(abs(float(v)) > 1e-9 for v in axis):
            node3d = {
                "type": "hole",
                "point": [float(pts[0][0]), float(pts[0][1]), float(pts[0][2])],
                "axis": [float(axis[0]), float(axis[1]), float(axis[2])],
                "diameter": float(dia),
            }
            if block.get("through_all") is True:
                node3d["through"] = True
            else:
                depth = block.get("depth")
                if not isinstance(depth, (int, float)) or depth <= 0:
                    raise ThinIrMappingError("RESOLVER_GAP", f"{name}: blind 3D HoleWzd requires positive depth")
                node3d["depth"] = float(depth)
            return node3d
        raise ThinIrMappingError(
            "RESOLVER_GAP",
            f"{name}: HoleWzd placed via 3DProfileFeature ({block.get('placement_sketch')!r}) lacks extracted 'axis' (re-run save_analysis with v0.9.10+)")
    plane_info = block.get("placement_plane")
    if not isinstance(plane_info, dict) or not isinstance(plane_info.get("frame"), dict):
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: HoleWzd requires placement_plane frame")
    frame = plane_info["frame"]
    origin = frame.get("origin")
    xdir = frame.get("xdir")
    ydir = frame.get("ydir")
    if not (isinstance(origin, list) and len(origin) == 3 and isinstance(xdir, list) and len(xdir) == 3 and isinstance(ydir, list) and len(ydir) == 3):
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: HoleWzd placement_plane frame is malformed")
    dx = float(pts[0][0]) - float(origin[0])
    dy = float(pts[0][1]) - float(origin[1])
    dz = float(pts[0][2]) - float(origin[2])
    cx = round(dx * float(xdir[0]) + dy * float(xdir[1]) + dz * float(xdir[2]), 6)
    cy = round(dx * float(ydir[0]) + dy * float(ydir[1]) + dz * float(ydir[2]), 6)
    ref_raw = plane_info.get("ref")
    datum = _DATUMS.get(ref_raw) if isinstance(ref_raw, str) else None
    if datum is not None:
        ref = {"datum": datum}
        off = plane_info.get("offset")
        if isinstance(off, (int, float)) and abs(float(off)) > 1e-9:
            ref["offset"] = float(off)
    else:
        ref = {"face": {"near": [float(pts[0][0]), float(pts[0][1]), float(pts[0][2])]}}
    node = {
        "type": "hole",
        "on": ref,
        "center": [cx, cy],
        "diameter": float(dia),
    }
    if block.get("through_all") is True:
        node["through"] = True
    else:
        depth = block.get("depth")
        if not isinstance(depth, (int, float)) or depth <= 0:
            raise ThinIrMappingError("RESOLVER_GAP", f"{name}: blind HoleWzd requires positive depth")
        node["depth"] = float(depth)
    return node


def _shell_node(feature: dict, block: dict) -> dict:
    name = feature.get("name")
    thickness = block.get("thickness")
    if not isinstance(thickness, (int, float)) or thickness <= 0:
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: shell requires positive thickness")
    node = {"type": "shell", "thickness": thickness}
    if block.get("outward") is True:
        node["outward"] = True
    rf = block.get("remove_faces")
    if isinstance(rf, list):
        node["remove_faces"] = copy.deepcopy(rf)
    return node


def _surface_extrude_node(feature: dict, block: dict) -> dict:
    """Wave S5-D (v0.15.3): Map ISurfExtrudeFeatureData -> IR surface_extrude node."""
    name = feature.get("name")
    depth = block.get("depth")
    end_cond = str(block.get("end") or "").strip().lower()
    if (not isinstance(depth, (int, float)) or depth <= 0) and end_cond in ("up_to_surface", "up_to_vertex", "up_to_body", "offset_from_surface"):
        depth = 0.025
    if not isinstance(depth, (int, float)) or depth <= 0:
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: surface_extrude requires positive depth")
    node = {"type": "surface_extrude", "depth": float(depth)}
    if block.get("reversed") is True:
        node["reversed"] = True
    if block.get("mid_plane") is True or block.get("end") == "mid_plane":
        node["mid_plane"] = True
    if block.get("cap_end") is True:
        node["cap_end"] = True
    if isinstance(block.get("draft_angle_deg"), (int, float)) and abs(float(block["draft_angle_deg"])) > 1e-9:
        node["draft_angle_deg"] = float(block["draft_angle_deg"])
        node["draft_outward"] = block.get("draft_outward") is True
    dp = block.get("direction_plane")
    if isinstance(dp, str) and dp.strip():
        node["direction_plane"] = _DATUMS.get(dp.strip(), dp.strip())
    return node


def _surface_offset_node(feature: dict, block: dict, feature_name_to_id: dict[str, str]) -> dict:
    """Wave S5-D (v0.15.3) + v0.26.12: Map ISurfaceOffsetFeatureData -> IR surface_offset node (with face_anchors)."""
    name = feature.get("name")
    dist = block.get("distance")
    if not isinstance(dist, (int, float)) or dist < 0:
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: surface_offset requires distance >= 0")
    ps = block.get("parent_surface")
    sid = feature_name_to_id.get(ps) if isinstance(ps, str) else None
    f_anchors = []
    for fa in (block.get("face_anchors") or []):
        if isinstance(fa, dict) and _is_valid_3d_point(fa.get("point")):
            anc = {"near": [float(v) for v in fa["point"][:3]]}
            if isinstance(fa.get("normal"), list) and len(fa["normal"]) >= 3:
                anc["normal"] = [float(v) for v in fa["normal"][:3]]
            f_anchors.append(anc)
    if not sid and not f_anchors:
        raise ThinIrMappingError(
            "RESOLVER_GAP",
            f"{name}: surface_offset parent_surface {ps!r} was not mapped to an earlier surface node")
    node: dict[str, Any] = {"type": "surface_offset", "distance": float(dist)}
    if sid:
        node["surface"] = sid
    if f_anchors:
        node["face_anchors"] = f_anchors
    node["reversed"] = bool(block.get("flip") is True)
    return node


def _surface_extend_node(feature: dict, block: dict, feature_name_to_id: dict[str, str]) -> dict:
    """Wave S5-D (v0.15.3): Map ISurfaceExtendFeatureData -> IR surface_extend node."""
    name = feature.get("name")
    dist = block.get("distance")
    if not isinstance(dist, (int, float)) or dist <= 0:
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: surface_extend requires positive distance")
    ps = block.get("parent_surface")
    sid = feature_name_to_id.get(ps) if isinstance(ps, str) else None
    if not sid:
        raise ThinIrMappingError(
            "RESOLVER_GAP",
            f"{name}: surface_extend parent_surface {ps!r} was not mapped to an earlier surface node")
    node = {"type": "surface_extend", "surface": sid, "distance": float(dist)}
    if block.get("extend_linear") is True:
        node["extend_linear"] = True
    ea_raw = block.get("edge_anchors")
    if isinstance(ea_raw, list) and ea_raw:
        anchors = []
        for e in ea_raw:
            if isinstance(e, dict) and isinstance(e.get("mid"), list) and len(e["mid"]) == 3:
                anc: dict[str, Any] = {"near": [float(e["mid"][0]), float(e["mid"][1]), float(e["mid"][2])]}
                if isinstance(e.get("kind"), str) and e["kind"] not in ("", "other"):
                    anc["kind"] = e["kind"]
                anchors.append(anc)
        if anchors:
            node["edge_anchors"] = anchors
    return node


def _sketch_3d_node(feature: dict, node_id: str, read_sketch) -> dict:
    """v0.16.0: Map 3DProfileFeature -> IR sketch_3d node."""
    name = feature.get("name")
    detail = read_sketch(name)
    if not isinstance(detail, dict) or not isinstance(detail.get("sketch"), dict):
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: 3D sketch detail lacks sketch payload")
    segments = detail["sketch"].get("segments")
    if not isinstance(segments, list) or not segments:
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: 3D sketch has no readable segments")
    entities = []
    for seg in segments:
        if not isinstance(seg, dict):
            continue
        sk = seg.get("kind")
        if sk == "line" and all(isinstance(seg.get(k), (int, float)) for k in ("x1", "y1", "z1", "x2", "y2", "z2")):
            ent = {"kind": "line", **{k: float(seg[k]) for k in ("x1", "y1", "z1", "x2", "y2", "z2")}}
        elif sk == "spline" and isinstance(seg.get("points"), list) and len(seg["points"]) >= 6 and len(seg["points"]) % 3 == 0:
            ent = {"kind": "spline", "points": [float(v) for v in seg["points"]]}
        elif sk == "arc/circle" and all(isinstance(seg.get(k), (int, float)) for k in ("x1", "y1", "z1", "xm", "ym", "zm", "x2", "y2", "z2")):
            ent = {"kind": "arc_3point", **{k: float(seg[k]) for k in ("x1", "y1", "z1", "xm", "ym", "zm", "x2", "y2", "z2")}}
        elif sk == "point" and all(isinstance(seg.get(k), (int, float)) for k in ("x", "y", "z")):
            ent = {"kind": "point", "x": float(seg["x"]), "y": float(seg["y"]), "z": float(seg["z"])}
        else:
            raise ThinIrMappingError("VOCABULARY_GAP", f"{name}: unsupported 3D sketch segment kind {sk!r}")
        if seg.get("construction") is True:
            ent["construction"] = True
        entities.append(ent)
    if not entities:
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: 3D sketch yielded 0 mappable entities")
    return {"id": node_id, "type": "sketch_3d", "profile": entities}


def _projected_curve_node(feature: dict, block: dict, ensure_curve_id, feature_name_to_id: dict[str, str]) -> dict:
    """v0.16.0: Map IProjectionCurveFeatureData -> IR projected_curve node."""
    name = feature.get("name")
    pfs = [p for p in (block.get("parent_features") or []) if isinstance(p, str)]
    sk_ids = []
    surf_id = None
    for pn in pfs:
        cid = ensure_curve_id(pn)
        if cid:
            if cid not in sk_ids:
                sk_ids.append(cid)
        elif pn in feature_name_to_id and surf_id is None:
            surf_id = feature_name_to_id[pn]
    if len(sk_ids) >= 2:
        node = {"type": "projected_curve", "sketches": sk_ids[:2]}
    elif len(sk_ids) == 1 and surf_id:
        node = {"type": "projected_curve", "sketch": sk_ids[0], "surface": surf_id}
    else:
        raise ThinIrMappingError(
            "RESOLVER_GAP",
            f"{name}: projected_curve requires 2 parent sketches or 1 sketch + 1 surface (got parents={pfs})")
    if block.get("reverse") is True:
        node["reversed"] = True
    return node


def _surface_boundary_node(feature: dict, block: dict, ensure_curve_id) -> dict:
    """v0.16.0 + v0.18.0 (R2): Map IBoundaryBossFeatureData -> IR surface_boundary node.

    Supports mixing sketch/curve profiles (`d1_curves`/`d2_curves`/`parent_curves`) with
    surface-edge 3D midpoint anchors (`profile_edges`/`direction2_edges`), including sweep-like
    `d1=1, d2>=1` boundary surfaces.
    """
    name = feature.get("name")

    def _edge_anchors_from(raw_list) -> list[dict]:
        out = []
        for e in (raw_list or []):
            if isinstance(e, dict) and _is_valid_3d_point(e.get("mid")):
                anc: dict = {"near": [float(v) for v in e["mid"]]}
                if _is_valid_3d_point(e.get("start")):
                    anc["start"] = [float(v) for v in e["start"][:3]]
                if _is_valid_3d_point(e.get("end")):
                    anc["end"] = [float(v) for v in e["end"][:3]]
                if isinstance(e.get("kind"), str) and e["kind"]:
                    anc["kind"] = e["kind"]
                if isinstance(e.get("length"), (int, float)) and not isinstance(e.get("length"), bool) and e["length"] > 0:
                    anc["length"] = float(e["length"])
                out.append(anc)
        return out

    d1_edges = _edge_anchors_from(block.get("profile_edges"))
    d2_edges = _edge_anchors_from(block.get("direction2_edges"))
    if not d1_edges and not d2_edges and isinstance(block.get("boundary_edges"), list) and block["boundary_edges"]:
        b_all = _edge_anchors_from(block["boundary_edges"])
        if len(b_all) == 4:
            def _se(ea, eb):
                for pa in (ea.get("start"), ea.get("end")):
                    if not _is_valid_3d_point(pa): continue
                    for pb in (eb.get("start"), eb.get("end")):
                        if not _is_valid_3d_point(pb): continue
                        if sum((pa[k] - pb[k]) ** 2 for k in range(3)) ** 0.5 < 2e-4:
                            return True
                return False
            opp = next((i for i in range(1, 4) if not _se(b_all[0], b_all[i])), 2)
            d1_edges = [b_all[0], b_all[opp]]
            d2_edges = [b_all[i] for i in range(1, 4) if i != opp]
        elif len(b_all) >= 2:
            d1_edges = [b_all[0], b_all[len(b_all) // 2]]
            d2_edges = [b_all[i] for i in range(len(b_all)) if i not in (0, len(b_all) // 2)]
        elif b_all:
            d1_edges = b_all

    d1_raw = block.get("d1_curves")
    d2_raw = block.get("d2_curves")
    if isinstance(d1_raw, list) or isinstance(d2_raw, list):
        d1_cids = []
        for pn in (d1_raw or []):
            if isinstance(pn, str):
                cid = ensure_curve_id(pn)
                if cid and cid not in d1_cids:
                    d1_cids.append(cid)
        d2_cids = []
        for pn in (d2_raw or []):
            if isinstance(pn, str):
                cid = ensure_curve_id(pn)
                if cid and cid not in d2_cids:
                    d2_cids.append(cid)
    else:
        pcurves = [p for p in (block.get("parent_curves") or []) if isinstance(p, str)]
        cids = []
        for pn in pcurves:
            cid = ensure_curve_id(pn)
            if cid and cid not in cids:
                cids.append(cid)
        d1_cnt = block.get("d1_curves_count")
        if isinstance(d1_cnt, int) and 1 <= d1_cnt < len(cids):
            d1_cids = cids[:d1_cnt]
            d2_cids = cids[d1_cnt:]
        else:
            # Preserve feature-tree creation order so the boundary surface normal matches the source.
            d1_cids = sorted(cids, key=lambda cid: int(cid[1:]) if cid.startswith("n") and cid[1:].isdigit() else 0)
            d2_cids = []

    total_d1 = len(d1_cids) + len(d1_edges)
    total_d2 = len(d2_cids) + len(d2_edges)
    if total_d1 < 1 or (total_d1 < 2 and total_d2 < 1):
        raise ThinIrMappingError(
            "RESOLVER_GAP",
            f"{name}: surface_boundary requires >= 2 Direction-1 curves/edges, or 1 D1 + >= 1 D2 "
            f"(got d1={total_d1} [curves={d1_cids}, edges={len(d1_edges)}], d2={total_d2} [curves={d2_cids}, edges={len(d2_edges)}])",
        )
    node: dict = {"type": "surface_boundary"}
    if d1_cids:
        node["profiles"] = d1_cids
    if d1_edges:
        node["profile_edges"] = d1_edges
        if block.get("profile_edges_first") is True:
            node["profile_edges_first"] = True
    if d2_cids:
        node["direction2_curves"] = d2_cids
    if d2_edges:
        node["direction2_edges"] = d2_edges
    if block.get("merge_result") is True:
        node["merge_result"] = True
    if block.get("merge_tangent_faces") is True:
        node["merge_tangent_faces"] = True
    # v0.23.0: Preserve G1/G2 boundary tangency metadata when reported by reader
    for tkey in ("start_tangency", "end_tangency", "d1_tangency", "d2_tangency"):
        if block.get(tkey) not in (None, "", "none"):
            node[tkey] = block[tkey]
    return node


def _record_unrecovered(unrecovered, feature_name: str, ftype: str, fields: list, reason: str) -> None:
    if unrecovered is None or not fields:
        return
    unrecovered.append({
        "feature": feature_name,
        "type": ftype,
        "fields": list(fields),
        "reason": reason,
    })


def _solid_loft_node(feature: dict, block: dict, ensure_curve_id, unrecovered=None) -> dict:
    """S1 (v0.17.1) + v0.23.0: Map solid loft (Blend) -> IR loft node with guide_curves & G1/G2 tangency."""
    name = feature.get("name", "Loft")
    pcurves = block.get("parent_curves") or block.get("profiles") or []
    cids = []
    for cname in pcurves:
        cid = ensure_curve_id(cname)
        if cid:
            cids.append(cid)
    if len(cids) < 2:
        raise ThinIrMappingError(
            "VOCABULARY_GAP",
            f"{name}: solid loft requires >= 2 resolvable prior sketch profiles (got {len(cids)} from {pcurves})")
    node: dict[str, Any] = {"type": "loft", "profiles": cids}
    gcurves = block.get("guide_curves") or []
    gids = [cid for g in gcurves if isinstance(g, str) for cid in (ensure_curve_id(g),) if cid]
    if gids:
        node["guide_curves"] = gids
    if block.get("merge_result") is False:
        node["merge_result"] = False
    if block.get("closed_loft") is True or block.get("closed") is True:
        node["closed"] = True
    if block.get("maintain_tangency") is True:
        node["maintain_tangency"] = True
    for tkey in ("start_tangency", "end_tangency"):
        if block.get(tkey) not in (None, "", "none"):
            node[tkey] = block[tkey]
    for tkey, lkey in (("start_tangency", "start_tangent_length"), ("end_tangency", "end_tangent_length")):
        # Tangent lengths only affect tangency-controlled ends (C# passes 1.0 default otherwise).
        if block.get(tkey) in ("normal_to_profile", "default"):
            val = block.get(lkey)
            if isinstance(val, (int, float)) and not isinstance(val, bool) and float(val) > 0:
                node[lkey] = float(val)
    for rkey in ("reverse_start_tangent", "reverse_end_tangent"):
        if block.get(rkey) is True:
            node[rkey] = True

    lost = []
    gcount = block.get("guide_curve_count")
    if isinstance(gcount, int) and not isinstance(gcount, bool) and gcount > len(gids):
        lost.append("guide_curves")
    for tkey in ("start_tangency", "end_tangency"):
        # CreateExtrude (Features.cs) only maps none / normal_to_profile / default to non-zero codes.
        if block.get(tkey) not in (None, "", "none", "normal_to_profile", "default"):
            lost.append(tkey)
    _record_unrecovered(
        unrecovered, name, "loft", lost,
        "loft replay cannot fully restore guide curves (non-sketch or unresolved) or tangency modes "
        "other than none/normal_to_profile/default (tangency_to_face, direction_vector, g1/g2 etc.)")
    return node


def _surface_sweep_node(feature: dict, block: dict, ensure_curve_id, feature_order_index: dict[str, int] | None = None) -> dict:
    """v0.24.0 / v0.26.12: Map SweepRefSurface (sweep with is_surface=True) -> IR surface_sweep node (including edge paths)."""
    name = feature.get("name", "Surface-Sweep")
    prof_name = block.get("profile_sketch")
    path_name = block.get("path_sketch")
    pcurves = block.get("parent_curves") or []
    p_edges = []
    for e in (block.get("path_edges") or []):
        if isinstance(e, dict) and _is_valid_3d_point(e.get("mid")):
            anc = {"near": [float(v) for v in e["mid"][:3]]}
            if isinstance(e.get("kind"), str) and e["kind"]:
                anc["kind"] = e["kind"]
            if isinstance(e.get("length"), (int, float)) and e["length"] > 0:
                anc["length"] = float(e["length"])
            p_edges.append(anc)
    if (not prof_name or (not path_name and not p_edges)) and len(pcurves) >= 2:
        prof_name = prof_name or pcurves[0]
        if not path_name and not p_edges:
            cand = pcurves[1]
            # Don't confuse base sketch of a `<N>` derived profile (e.g. Sketch329<4> & Sketch329) with path
            if isinstance(prof_name, str) and prof_name.startswith(cand + "<"):
                pass
            else:
                path_name = cand
    elif not path_name and not p_edges and len(pcurves) == 1 and block.get("circular_profile") is True:
        path_name = pcurves[0]
    order = feature_order_index or {}
    prof_key = prof_name.split("<", 1)[0] if isinstance(prof_name, str) and "<" in prof_name else prof_name
    path_key = path_name.split("<", 1)[0] if isinstance(path_name, str) and "<" in path_name else path_name
    path_before_prof = (
        isinstance(prof_name, str)
        and isinstance(path_name, str)
        and order.get(path_name, order.get(path_key, 10**9)) < order.get(prof_name, order.get(prof_key, 10**9))
    )
    if path_before_prof:
        path_id = ensure_curve_id(path_name) if path_name else None
        if not path_id and isinstance(path_name, str) and "<" in path_name:
            path_id = ensure_curve_id(path_name.split("<", 1)[0])
        prof_id = ensure_curve_id(prof_name) if prof_name else None
        if not prof_id and isinstance(prof_name, str) and "<" in prof_name:
            prof_id = ensure_curve_id(prof_name.split("<", 1)[0])
    else:
        prof_id = ensure_curve_id(prof_name) if prof_name else None
        if not prof_id and isinstance(prof_name, str) and "<" in prof_name:
            prof_id = ensure_curve_id(prof_name.split("<", 1)[0])
        path_id = ensure_curve_id(path_name) if path_name else None
        if not path_id and isinstance(path_name, str) and "<" in path_name:
            path_id = ensure_curve_id(path_name.split("<", 1)[0])
    if block.get("circular_profile") is True and (path_id or p_edges):
        node: dict[str, Any] = {
            "type": "surface_sweep",
            "circular_profile": True,
            "circular_diameter": float(block.get("circular_diameter") or 0.0),
        }
        if path_id:
            node["path"] = path_id
        else:
            node["path_edges"] = p_edges
    elif prof_id and (path_id or p_edges):
        node = {"type": "surface_sweep", "sketch": prof_id}
        if path_id:
            node["path"] = path_id
        else:
            node["path_edges"] = p_edges
    elif isinstance(block.get("boundary_edges"), list) and block["boundary_edges"]:
        # v0.26.13: Edge-profile sweep or SelectionManager-path sweep recovered via rollback boundary_edges.
        def _mk_sw_anc(e):
            a = {"near": [float(v) for v in e["mid"][:3]]}
            if _is_valid_3d_point(e.get("start")): a["start"] = [float(v) for v in e["start"][:3]]
            if _is_valid_3d_point(e.get("end")): a["end"] = [float(v) for v in e["end"][:3]]
            if isinstance(e.get("kind"), str) and e["kind"]: a["kind"] = e["kind"]
            if isinstance(e.get("length"), (int, float)) and e["length"] > 0: a["length"] = float(e["length"])
            return a
        b_all = [_mk_sw_anc(e) for e in block["boundary_edges"] if isinstance(e, dict) and _is_valid_3d_point(e.get("mid"))]
        if block.get("circular_profile") is True and b_all:
            # Pick longest edge as tube spine/path
            best_b = max(b_all, key=lambda a: float(a.get("length") or 0.0))
            node = {
                "type": "surface_sweep",
                "circular_profile": True,
                "circular_diameter": float(block.get("circular_diameter") or 0.0),
                "path_edges": [best_b],
            }
        elif len(b_all) >= 2:
            def _se_sw(ea, eb):
                for pa in (ea.get("start"), ea.get("end")):
                    if not _is_valid_3d_point(pa): continue
                    for pb in (eb.get("start"), eb.get("end")):
                        if not _is_valid_3d_point(pb): continue
                        if sum((pa[k] - pb[k]) ** 2 for k in range(3)) ** 0.5 < 2e-4: return True
                return False
            if len(b_all) == 4:
                opp = next((i for i in range(1, 4) if not _se_sw(b_all[0], b_all[i])), 2)
                d1e, d2e = [b_all[0], b_all[opp]], [b_all[i] for i in range(1, 4) if i != opp]
            else:
                d1e = [b_all[0], b_all[len(b_all) // 2]]
                d2e = [b_all[i] for i in range(len(b_all)) if i not in (0, len(b_all) // 2)]
            node = {"type": "surface_boundary", "profile_edges": d1e}
            if d2e: node["direction2_edges"] = d2e
            if prof_id: node["profiles"] = [prof_id]
            if path_id: node["direction2_curves"] = [path_id]
        else:
            raise ThinIrMappingError(
                "VOCABULARY_GAP",
                f"{name}: surface_sweep requires resolvable profile ({prof_name}) and path ({path_name} / path_edges={len(p_edges)})",
            )
    else:
        raise ThinIrMappingError(
            "VOCABULARY_GAP",
            f"{name}: surface_sweep requires resolvable profile ({prof_name}) and path ({path_name} / path_edges={len(p_edges)})")
    gcurves = block.get("guide_curves") or []
    gids = [cid for g in gcurves if isinstance(g, str) for cid in (ensure_curve_id(g),) if cid]
    if gids:
        node["guide_curves"] = gids
    if block.get("merge_tangent_faces") is True:
        node["merge_tangent_faces"] = True
    return node


def _helix_node(feature: dict, block: dict) -> dict:
    """Map SolidWorks Helix/Spiral feature block -> IR helix node."""
    dby = str(block.get("defined_by") or "pitch_and_revolution").strip().lower()
    if dby not in ("pitch_and_revolution", "height_and_revolution", "height_and_pitch"):
        dby = "pitch_and_revolution"
    node: dict = {"type": "helix", "defined_by": dby}
    if dby in ("pitch_and_revolution", "height_and_pitch") and isinstance(block.get("pitch"), (int, float)) and block["pitch"] > 0:
        node["pitch"] = float(block["pitch"])
    if dby in ("pitch_and_revolution", "height_and_revolution") and isinstance(block.get("revolutions"), (int, float)) and block["revolutions"] > 0:
        node["revolutions"] = float(block["revolutions"])
    if dby in ("height_and_revolution", "height_and_pitch") and isinstance(block.get("height"), (int, float)) and block["height"] > 0:
        node["height"] = float(block["height"])
    if isinstance(block.get("start_angle"), (int, float)) and not isinstance(block.get("start_angle"), bool):
        node["start_angle"] = float(block["start_angle"])
    if block.get("clockwise") is True:
        node["clockwise"] = True
    if block.get("reverse") is True:
        node["reverse"] = True
    if isinstance(block.get("taper_angle"), (int, float)) and block["taper_angle"] > 0:
        node["taper_angle"] = float(block["taper_angle"])
    if block.get("taper_outward") is True:
        node["taper_outward"] = True
    return node


def _solid_sweep_node(feature: dict, block: dict, ensure_curve_id, unrecovered=None) -> dict:
    """S1 (v0.17.1) + v0.23.0: Map solid sweep (Sweep) -> IR sweep node with guide_curves & verified twist."""
    name = feature.get("name", "Sweep")
    prof_name = block.get("profile_sketch")
    path_name = block.get("path_sketch")
    pcurves = block.get("parent_curves") or []
    if (not prof_name or not path_name) and len(pcurves) >= 2:
        prof_name = prof_name or pcurves[0]
        path_name = path_name or pcurves[1]
    # Resolve guides and path FIRST and the profile LAST: ensure_curve_id emits sketch nodes into
    # `nodes` on first encounter, and sweep replay requires the profile sketch to be the LAST
    # created sketch (activeProfileSketchName) and immediately precede the sweep node in IR.
    gcurves = block.get("guide_curves") or []
    gids = [cid for g in gcurves if isinstance(g, str) for cid in (ensure_curve_id(g),) if cid]
    path_id = ensure_curve_id(path_name) if path_name else None
    prof_id = ensure_curve_id(prof_name) if prof_name else None
    if not prof_id or not path_id:
        raise ThinIrMappingError(
            "VOCABULARY_GAP",
            f"{name}: solid sweep requires resolvable profile ({prof_name}) and path ({path_name}) sketches")
    if prof_id == path_id:
        raise ThinIrMappingError(
            "VOCABULARY_GAP", f"{name}: sweep profile and path must reference different sketches")
    node: dict[str, Any] = {"type": "sweep", "sketch": prof_id, "path": path_id}
    if block.get("operation") == "cut" or "cut" in str(feature.get("type") or "").lower():
        node["operation"] = "cut"
    if gids:
        node["guide_curves"] = gids
    if block.get("merge_result") is False:
        node["merge_result"] = False
    if block.get("merge_tangent_faces") is True:
        node["merge_tangent_faces"] = True
    if block.get("keep_normal_constant") is True:
        node["keep_normal_constant"] = True
    twist_rad = None
    preserve_twist_deg = None
    if isinstance(block.get("twist_angle"), (int, float)) and not isinstance(block.get("twist_angle"), bool):
        if abs(float(block["twist_angle"])) > 1e-9:
            twist_rad = float(block["twist_angle"])
    elif isinstance(block.get("twist_angle_deg"), (int, float)) and not isinstance(block.get("twist_angle_deg"), bool):
        if abs(float(block["twist_angle_deg"])) > 1e-6:
            preserve_twist_deg = float(block["twist_angle_deg"])
            twist_rad = math.radians(preserve_twist_deg)
    elif isinstance(block.get("twist_turns"), (int, float)) and not isinstance(block.get("twist_turns"), bool):
        if abs(float(block["twist_turns"])) > 1e-6:
            twist_rad = float(block["twist_turns"]) * 2.0 * math.pi
    if twist_rad is not None:
        if not (block.get("twist_verified") is True or block.get("twist_control_type")):
            raise ThinIrMappingError("VOCABULARY_GAP", f"{name}: twisted sweep not auto-mapped without verified twist params")
        if block.get("twist_reverse") is True and twist_rad > 0:
            twist_rad = -twist_rad
            if preserve_twist_deg is not None:
                preserve_twist_deg = -preserve_twist_deg
        node["twist_ctrl"] = str(block.get("twist_control_type") or "constant_twist_along_path")
        node["twist_angle"] = round(twist_rad, 9)
        if preserve_twist_deg is not None:
            node["twist_angle_deg"] = preserve_twist_deg
    elif block.get("twist_control_type") in ("constant_twist_along_path", "normal_constant_twist_along_path"):
        raise ThinIrMappingError("VOCABULARY_GAP", f"{name}: twisted sweep missing twist_angle")
    else:
        # Guard legacy artifacts whose ISweepFeatureData read omitted twist fields while keeping a large D4 twist dimension
        for _d in feature.get("dimensions") or []:
            if not isinstance(_d, dict):
                continue
            _dn = str(_d.get("name") or "")
            _dv = _d.get("value_si")
            if _dn.upper().startswith("D4@") and isinstance(_dv, (int, float)) and abs(float(_dv)) > 0.5:
                raise ThinIrMappingError(
                    "VOCABULARY_GAP",
                    f"{name}: sweep carries uncaptured twist-like dimension '{_dn}'={_dv!r} without verified twist metadata",
                )

    lost = []
    if block.get("maintain_tangency") is True:
        lost.append("maintain_tangency")
    gcount = block.get("guide_curve_count")
    if (isinstance(gcount, int) and not isinstance(gcount, bool) and gcount > len(gids)) or (
        len(gcurves) > len(gids)
    ):
        lost.append("guide_curves")
    _record_unrecovered(
        unrecovered, name, "sweep", lost,
        "sweep replay (lower_sweep) does not replay maintain_tangency or unresolvable/non-sketch guide curves")
    return node


def _rib_node(feature: dict, block: dict, ensure_curve_id) -> dict:
    """S1 (v0.17.1): Map simple rib (Rib) -> IR rib node (strict fail-closed)."""
    name = feature.get("name", "Rib")
    thick = block.get("thickness")
    if not isinstance(thick, (int, float)) or float(thick) <= 0.0:
        raise ThinIrMappingError("VOCABULARY_GAP", f"{name}: rib requires positive thickness (got {thick!r})")
    sk_name = block.get("sketch") or (block.get("parent_curves") or [None])[0]
    sk_id = ensure_curve_id(sk_name) if sk_name else None
    if not sk_id:
        raise ThinIrMappingError("VOCABULARY_GAP", f"{name}: rib requires resolvable prior sketch ({sk_name!r})")
    node: dict[str, Any] = {"type": "rib", "sketch": sk_id, "thickness": float(thick)}
    if block.get("side") in ("both", "left", "right", "first", "second"):
        node["side"] = block["side"]
    if isinstance(block.get("flip_material"), bool):
        node["flip_material"] = block["flip_material"]
    return node


def _surface_loft_node(feature: dict, block: dict, ensure_curve_id, nodes: Optional[list] = None) -> dict:
    """v0.16.0 + v0.23.0 + v0.26.7 + v0.26.12: Map surface loft (BlendRefSurface) -> IR surface_boundary
    with guide_curves, tangency, and outer boundary_edges fallback for edge-based lofts.
    """
    name = feature.get("name")
    pcurves = [p for p in (block.get("parent_curves") or []) if isinstance(p, str)]
    cids = []
    for pn in pcurves:
        cid = ensure_curve_id(pn)
        if not cid and "<" in pn:
            cid = ensure_curve_id(pn.split("<", 1)[0])
        if cid and cid not in cids:
            cids.append(cid)
    # v0.26.12: Edge-based BlendRefSurface fallback using outer boundary_edges of the loft's faces.
    raw_bedges = [e for e in (block.get("boundary_edges") or []) if isinstance(e, dict) and _is_valid_3d_point(e.get("mid"))]
    if len(cids) < 2 and raw_bedges:
        def _mk_anc(e):
            anc = {"near": [float(v) for v in e["mid"][:3]]}
            if _is_valid_3d_point(e.get("start")):
                anc["start"] = [float(v) for v in e["start"][:3]]
            if _is_valid_3d_point(e.get("end")):
                anc["end"] = [float(v) for v in e["end"][:3]]
            if isinstance(e.get("kind"), str) and e["kind"]:
                anc["kind"] = e["kind"]
            if isinstance(e.get("length"), (int, float)) and e["length"] > 0:
                anc["length"] = float(e["length"])
            return anc

        def _shares_endpoint(ea, eb, tol=2e-4):
            pts_a = [ea.get("start"), ea.get("end")]
            pts_b = [eb.get("start"), eb.get("end")]
            for pa in pts_a:
                if not _is_valid_3d_point(pa):
                    continue
                for pb in pts_b:
                    if not _is_valid_3d_point(pb):
                        continue
                    if ((pa[0]-pb[0])**2 + (pa[1]-pb[1])**2 + (pa[2]-pb[2])**2) ** 0.5 < tol:
                        return True
            return False

        # Partition boundary edges into opposite pairs (D1 profile_edges vs D2 direction2_edges)
        d1_edges, d2_edges = [], []
        if len(raw_bedges) == 4:
            e0 = raw_bedges[0]
            opp_idx = next((i for i in range(1, 4) if not _shares_endpoint(e0, raw_bedges[i])), 2)
            d1_edges = [_mk_anc(e0), _mk_anc(raw_bedges[opp_idx])]
            d2_edges = [_mk_anc(raw_bedges[i]) for i in range(1, 4) if i != opp_idx]
        elif len(raw_bedges) >= 2:
            d1_edges = [_mk_anc(raw_bedges[0]), _mk_anc(raw_bedges[len(raw_bedges) // 2])]
            d2_edges = [_mk_anc(raw_bedges[i]) for i in range(len(raw_bedges)) if i not in (0, len(raw_bedges) // 2)]
        else:
            d1_edges = [_mk_anc(raw_bedges[0])]

        node: dict[str, Any] = {"type": "surface_boundary", "profiles": list(cids)}
        if d1_edges:
            node["profile_edges"] = d1_edges
        if d2_edges:
            node["direction2_edges"] = d2_edges
        if block.get("maintain_tangency") is True:
            node["merge_tangent_faces"] = True
        return node
    if len(cids) < 2:
        raise ThinIrMappingError(
            "RESOLVER_GAP",
            f"{name}: surface loft requires >= 2 resolvable curve profiles (got {len(cids)} from {pcurves}, boundary_edges={len(raw_bedges)})")
    gcurves = block.get("guide_curves") or []
    gids = [cid for g in gcurves if isinstance(g, str) for cid in (ensure_curve_id(g),) if cid and cid not in cids]
    # v0.26.12: When BlendRefSurface lacks ILoftFeatureData (definition_available=False) and mixes
    # >= 2 planar 2D sketch cross-sections with 1+ 3D sketch splines, the 3D sketch(es) are guide
    # curves (direction2_curves), not cross-section profiles (e.g. PS5 Surface-Loft1).
    if block.get("definition_available") is False and not gids and isinstance(nodes, list):
        by_id_p = {nd.get("id"): nd for nd in nodes if isinstance(nd, dict)}
        sk2 = [cid for cid in cids if (by_id_p.get(cid) or {}).get("type") == "sketch"]
        sk3 = [cid for cid in cids if (by_id_p.get(cid) or {}).get("type") == "sketch_3d"]
        if len(cids) >= 3 and len(sk2) >= 2 and sk3 and len(sk2) + len(sk3) == len(cids):
            cids = sk2
            gids = sk3
        elif len(cids) == 2 and len(sk2) == 1 and len(sk3) == 1 and raw_bedges:
            # v0.26.12: Tube loft between 1 2D sketch profile + 1 surface edge profile along 1 3D guide spline
            # (e.g. PS5 Surface-Loft8: Sketch359 -> Surface-Sweep9 end edge along 3DSketch51).
            sk2_orig = ((by_id_p.get(sk2[0]) or {}).get("frame") or {}).get("origin")
            best_e = raw_bedges[0]
            if _is_valid_3d_point(sk2_orig) and len(raw_bedges) >= 2:
                best_e = max(
                    raw_bedges,
                    key=lambda e: sum((e["mid"][k] - sk2_orig[k]) ** 2 for k in range(3)),
                )
            anc_e = {"near": [float(v) for v in best_e["mid"][:3]]}
            if _is_valid_3d_point(best_e.get("start")):
                anc_e["start"] = [float(v) for v in best_e["start"][:3]]
            if _is_valid_3d_point(best_e.get("end")):
                anc_e["end"] = [float(v) for v in best_e["end"][:3]]
            if isinstance(best_e.get("kind"), str) and best_e["kind"]:
                anc_e["kind"] = best_e["kind"]
            if isinstance(best_e.get("length"), (int, float)) and best_e["length"] > 0:
                anc_e["length"] = float(best_e["length"])
            node = {
                "type": "surface_boundary",
                "profiles": sk2,
                "profile_edges": [anc_e],
                "direction2_curves": sk3,
            }
            if block.get("maintain_tangency") is True:
                node["merge_tangent_faces"] = True
            return node
    if len(cids) == 2 and isinstance(nodes, list):
        by_id = {nd.get("id"): nd for nd in nodes if isinstance(nd, dict)}
        for idx_multi, idx_guide in ((0, 1), (1, 0)):
            nd_m = by_id.get(cids[idx_multi])
            if not isinstance(nd_m, dict) or nd_m.get("type") != "sketch_3d":
                continue
            lines = [e for e in (nd_m.get("profile") or []) if isinstance(e, dict) and not e.get("construction") and e.get("kind") == "line"]
            non_c = [e for e in (nd_m.get("profile") or []) if isinstance(e, dict) and not e.get("construction")]
            if len(lines) >= 2 and len(lines) == len(non_c):
                # Check that lines are disconnected (no shared endpoints within 0.1 mm)
                disconnected = True
                for i in range(len(lines)):
                    p1 = (lines[i]["x1"], lines[i]["y1"], lines[i]["z1"])
                    p2 = (lines[i]["x2"], lines[i]["y2"], lines[i]["z2"])
                    for j in range(i + 1, len(lines)):
                        q1 = (lines[j]["x1"], lines[j]["y1"], lines[j]["z1"])
                        q2 = (lines[j]["x2"], lines[j]["y2"], lines[j]["z2"])
                        for a in (p1, p2):
                            for b in (q1, q2):
                                if ((a[0]-b[0])**2 + (a[1]-b[1])**2 + (a[2]-b[2])**2) ** 0.5 < 1e-4:
                                    disconnected = False
                                    break
                            if not disconnected:
                                break
                        if not disconnected:
                            break
                    if not disconnected:
                        break
                if disconnected:
                    split_ids = []
                    for seg in lines:
                        sid = "n%d" % (len(nodes) + 1)
                        nodes.append({"id": sid, "type": "sketch_3d", "profile": [dict(seg)]})
                        split_ids.append(sid)
                    gids = [cids[idx_guide]] + [g for g in gids if g != cids[idx_guide]]
                    cids = split_ids
                    break
    node: dict[str, Any] = {"type": "surface_boundary", "profiles": cids}
    if gids:
        node["direction2_curves"] = gids
    if block.get("merge_result") is True:
        node["merge_result"] = True
    if block.get("merge_tangent_faces") is True:
        node["merge_tangent_faces"] = True
    for tkey in ("start_tangency", "end_tangency"):
        if block.get(tkey) not in (None, "", "none"):
            node[tkey] = block[tkey]
    return node


def _surface_fill_node(feature: dict, block: dict, ensure_curve_id) -> dict:
    """v0.16.0 / v0.26.11: Map IFillSurfaceFeatureData -> IR surface_fill node (curves + boundary_edges + constraint_curves)."""
    name = feature.get("name")
    b_edges = []
    for e in (block.get("boundary_edges") or []):
        if isinstance(e, dict) and _is_valid_3d_point(e.get("mid")):
            anc = {"near": [float(v) for v in e["mid"][:3]]}
            if isinstance(e.get("kind"), str) and e["kind"]:
                anc["kind"] = e["kind"]
            if isinstance(e.get("length"), (int, float)) and e["length"] > 0:
                anc["length"] = float(e["length"])
            b_edges.append(anc)
    cc_raw = [c for c in (block.get("constraint_curves") or []) if isinstance(c, str)]
    cc_ids = []
    for cn in cc_raw:
        cid = ensure_curve_id(cn)
        if cid and cid not in cc_ids:
            cc_ids.append(cid)
    b_curves_raw = [c for c in (block.get("boundary_curves") or []) if isinstance(c, str)]
    if b_curves_raw or b_edges:
        cids = []
        for pn in b_curves_raw:
            cid = ensure_curve_id(pn)
            if cid and cid not in cids:
                cids.append(cid)
    else:
        pfs = [p for p in (block.get("parent_features") or []) if isinstance(p, str)]
        cids = []
        for pn in pfs:
            if pn in cc_raw:
                continue
            cid = ensure_curve_id(pn)
            if cid and cid not in cids:
                cids.append(cid)
    if not cids and not b_edges:
        raise ThinIrMappingError(
            "RESOLVER_GAP",
            f"{name}: surface_fill requires >= 1 resolvable boundary curve/sketch or boundary_edges (got parents={block.get('parent_features')})")
    node = {
        "type": "surface_fill",
        "resolution": int(block.get("resolution") or 3),
        "optimize_surface": bool(block.get("optimize_surface", True)),
    }
    if cids:
        node["boundaries"] = cids
    if b_edges:
        node["boundary_edges"] = b_edges
    if cc_ids:
        node["constraint_curves"] = cc_ids
    if block.get("try_to_form_solid") is True:
        node["try_to_form_solid"] = True
    if block.get("merge") is True:
        node["merge_result"] = True
    return node


def _compact_body_anchors(raw_anchors) -> list[dict]:
    """v0.27.0: Normalize Analyze.cs body_anchors into compact portable geometric body anchors."""
    out = []
    for a in (raw_anchors or []):
        if not isinstance(a, dict):
            continue
        cen = a.get("centroid")
        if not _is_valid_3d_point(cen):
            continue
        anc: dict = {"centroid": [float(v) for v in cen[:3]]}
        if isinstance(a.get("area"), (int, float)) and a["area"] >= 0:
            anc["area"] = float(a["area"])
        if isinstance(a.get("is_sheet"), bool):
            anc["is_sheet"] = a["is_sheet"]
        bx = a.get("box")
        if isinstance(bx, list) and len(bx) == 6 and all(isinstance(v, (int, float)) for v in bx):
            anc["box"] = [float(v) for v in bx]
        out.append(anc)
    return out


def _knit_surface_node(feature: dict, block: dict, feature_name_to_id: dict[str, str]) -> dict:
    """v0.16.0 + v0.27.0: Map ISurfaceKnitFeatureData -> IR knit_surface node."""
    name = feature.get("name")
    pfs = [p for p in (block.get("parent_features") or []) if isinstance(p, str)]
    sids = []
    for pn in pfs:
        sid = feature_name_to_id.get(pn)
        if sid and sid not in sids:
            sids.append(sid)
    if not sids:
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: knit_surface lacks mapped parent surface nodes (parents={pfs})")
    node = {"type": "knit_surface", "surfaces": sids}
    if block.get("try_to_form_solid") is True:
        node["try_to_form_solid"] = True
    if block.get("merge_entities") is False:
        node["merge_entities"] = False
    if block.get("gap_control") is True:
        node["gap_control"] = True
    tol = block.get("knit_tolerance")
    if isinstance(tol, (int, float)) and tol > 0:
        node["knit_tolerance"] = float(tol)
    b_anchors = _compact_body_anchors(block.get("body_anchors"))
    if b_anchors:
        node["body_anchors"] = b_anchors
    return node


def _thicken_node(feature: dict, block: dict, feature_name_to_id: dict[str, str]) -> dict:
    """v0.16.0: Map IThickenFeatureData -> IR thicken node."""
    name = feature.get("name")
    th = block.get("thickness")
    if not isinstance(th, (int, float)) or th <= 0:
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: thicken requires positive thickness")
    pfs = [p for p in (block.get("parent_features") or []) if isinstance(p, str)]
    sid = next((feature_name_to_id[p] for p in pfs if p in feature_name_to_id), None)
    if not sid:
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: thicken lacks mapped parent surface node (parents={pfs})")
    node = {"type": "thicken", "surface": sid, "thickness": float(th)}
    node["side"] = block["side"] if block.get("side") in ("side1", "side2", "both") else "side1"
    if block.get("fill_volume") is True:
        node["fill_volume"] = True
    if block.get("merge_result") is False:
        node["merge_result"] = False
    return node


def _ruled_surface_node(feature: dict, block: dict, feature_name_to_id: dict[str, str]) -> dict:
    """v0.16.0: Map IRuledSurfaceFeatureData -> IR ruled_surface node."""
    name = feature.get("name")
    dist = block.get("distance")
    if not isinstance(dist, (int, float)) or dist <= 0:
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: ruled_surface requires positive distance")
    pfs = [p for p in (block.get("parent_features") or []) if isinstance(p, str)]
    sid = next((feature_name_to_id[p] for p in pfs if p in feature_name_to_id), None)
    e_anchors = []
    for ea in (block.get("edge_anchors") or []):
        if isinstance(ea, dict) and _is_valid_3d_point(ea.get("mid")):
            anc = {"near": [float(v) for v in ea["mid"][:3]]}
            if isinstance(ea.get("kind"), str) and ea["kind"]:
                anc["kind"] = ea["kind"]
            if isinstance(ea.get("length"), (int, float)) and ea["length"] > 0:
                anc["length"] = float(ea["length"])
            e_anchors.append(anc)
    if not sid and not e_anchors:
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: ruled_surface lacks mapped parent surface node (parents={pfs})")
    node: dict[str, Any] = {
        "type": "ruled_surface",
        "ruled_type": str(block.get("ruled_type") or "normal"),
        "distance": float(dist),
    }
    if sid:
        node["surface"] = sid
    if e_anchors:
        node["edge_anchors"] = e_anchors
    if block.get("trim_and_knit") is True:
        node["trim_and_knit"] = True
    if block.get("connect_surface") is False:
        node["connect_surface"] = False
    return node


def _extract_face_anchor_list(raw_anchors) -> list[dict]:
    """Convert Analyze.cs ExtractFaceAnchors items -> IR geometric face anchors [{near:[x,y,z], ...}]."""
    out = []
    for a in (raw_anchors or []):
        if not isinstance(a, dict):
            continue
        pt = a.get("point")
        if not _is_valid_3d_point(pt):
            continue
        anc: dict = {"near": [float(v) for v in pt[:3]]}
        if a.get("planar") is True and _is_valid_3d_point(a.get("normal")):
            anc["normal"] = [float(v) for v in a["normal"][:3]]
        out.append(anc)
    return out


def _trim_surface_node(
    feature: dict,
    block: dict,
    feature_name_to_id: dict[str, str],
    ensure_curve_id,
    node_type_by_id: dict[str, str] | None = None,
) -> dict:
    """v0.20.0: Map ISurfaceTrimFeatureData (trim_surface) -> IR trim_surface node."""
    name = feature.get("name")
    pick_pts = [
        [float(v) for v in pt[:3]]
        for pt in (block.get("pick_points") or [])
        if _is_valid_3d_point(pt)
    ]
    if not pick_pts:
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: trim_surface lacks pick_points")
    tools_raw = [t for t in (block.get("trim_tools") or []) if isinstance(t, str) and t.strip()]
    is_mutual = str(block.get("trim_type") or "standard").lower() == "mutual"
    kor = str(block.get("keep_or_remove") or "keep").strip().lower()
    if kor not in ("keep", "remove"):
        kor = "keep"
    if is_mutual:
        sbs = []
        mapped_raw = []
        for tn in tools_raw:
            sid = feature_name_to_id.get(tn)
            if sid:
                mapped_raw.append(sid)
                if sid not in sbs:
                    sbs.append(sid)
        # v0.26.12: Multi-body surface features (e.g. Ruled Surface with connect_surface=False)
        # can mutually trim their own 2+ sheet bodies (tools=['Ruled Surface5', 'Ruled Surface5']).
        if len(sbs) < 2 and len(mapped_raw) >= 2:
            sbs = mapped_raw
        if len(sbs) < 2:
            raise ThinIrMappingError(
                "RESOLVER_GAP",
                f"{name}: mutual trim_surface requires >= 2 mapped surface bodies (tools={tools_raw})")
        return {
            "type": "trim_surface",
            "mutual": True,
            "surface_bodies": sbs,
            "keep_or_remove": kor,
            "pick_points": pick_pts,
        }
    # Standard trim: prefer datum plane, user-created RefPlane (trim_plane), or sketch among trim_tools
    # (GetParents also includes the trimmed target surface).
    tool_id = None
    for tn in tools_raw:
        if tn in _DATUMS:
            tool_id = _DATUMS[tn]
            break
    if not tool_id:
        _CURVE_TYPES = {"sketch", "sketch_3d", "projected_curve", "composite_curve", "helix"}
        for tn in tools_raw:
            if tn in feature_name_to_id and node_type_by_id is not None:
                if node_type_by_id.get(feature_name_to_id[tn], "") not in _CURVE_TYPES:
                    continue
            cid = ensure_curve_id(tn)
            if cid:
                tool_id = cid
                break
    trim_plane = block.get("trim_plane")
    if not tool_id and isinstance(trim_plane, dict) and all(
        _is_valid_3d_point(trim_plane.get(k)) for k in ("origin", "xdir", "ydir")
    ):
        return {
            "type": "trim_surface",
            "mutual": False,
            "trim_plane": {
                "origin": [float(v) for v in trim_plane["origin"][:3]],
                "xdir": [float(v) for v in trim_plane["xdir"][:3]],
                "ydir": [float(v) for v in trim_plane["ydir"][:3]],
            },
            "keep_or_remove": kor,
            "pick_points": pick_pts,
        }
    if not tool_id:
        for tn in tools_raw:
            if tn in feature_name_to_id:
                tool_id = feature_name_to_id[tn]
                break
    if not tool_id:
        raise ThinIrMappingError(
            "RESOLVER_GAP",
            f"{name}: standard trim_surface lacks mapped trim_tool (tools={tools_raw})")
    return {
        "type": "trim_surface",
        "mutual": False,
        "trim_tool": tool_id,
        "keep_or_remove": kor,
        "pick_points": pick_pts,
    }


def _delete_face_node(feature: dict, block: dict) -> dict:
    """v0.20.0: Map IDeleteFaceFeatureData (delete_face) -> IR delete_face node."""
    name = feature.get("name")
    faces = _extract_face_anchor_list(block.get("face_anchors"))
    if not faces:
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: delete_face lacks face_anchors")
    opt = str(block.get("option") or "delete")
    if opt not in ("delete", "delete_and_patch", "delete_and_fill"):
        opt = "delete"
    return {"type": "delete_face", "faces": faces, "option": opt}


def _split_line_node(feature: dict, block: dict, ensure_curve_id, feature_name_to_id: Optional[dict[str, str]] = None) -> dict:
    """v0.20.0 + v0.26.5: Map ISplitLineFeatureData (projection / silhouette / intersection) -> IR split_line node."""
    name = feature.get("name")
    faces = _extract_face_anchor_list(block.get("face_anchors"))
    if not faces:
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: split_line lacks face_anchors")
    st = str(block.get("split_type") or "projection").lower()
    node: dict = {"type": "split_line", "split_type": st, "faces": faces}
    if st == "silhouette":
        pl = block.get("plane")
        if not isinstance(pl, str) or not pl.strip():
            raise ThinIrMappingError("RESOLVER_GAP", f"{name}: silhouette split_line lacks pull plane")
        node["plane"] = _DATUMS.get(pl.strip(), pl.strip())
    elif st == "intersection":
        raw_tools = block.get("split_tools") or []
        fmap = feature_name_to_id or {}
        tids = []
        for tn in raw_tools:
            if isinstance(tn, str) and tn in fmap and fmap[tn] not in tids:
                tids.append(fmap[tn])
        if not tids:
            raise ThinIrMappingError(
                "RESOLVER_GAP", f"{name}: intersection split_line lacks mapped split_tools ({raw_tools!r})")
        node["split_tools"] = tids
    else:
        sk_name = block.get("sketch") or feature.get("parent_sketch")
        sk_id = ensure_curve_id(sk_name) if isinstance(sk_name, str) and sk_name.strip() else None
        if not sk_id:
            raise ThinIrMappingError("RESOLVER_GAP", f"{name}: projection split_line lacks mapped sketch ({sk_name!r})")
        node["sketch"] = sk_id
    if block.get("single_direction") is True:
        node["single_direction"] = True
    if block.get("flip_direction") is True:
        node["flip_direction"] = True
    return node


def _move_face_node(feature: dict, block: dict) -> dict:
    """v0.20.0: Map IMoveFaceFeatureData (move_face) -> IR move_face node."""
    name = feature.get("name")
    faces = _extract_face_anchor_list(block.get("face_anchors"))
    if not faces:
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: move_face lacks face_anchors")
    mt = str(block.get("move_type") or "offset").lower()
    if mt not in ("offset", "translate", "rotate"):
        mt = "offset"
    node: dict = {"type": "move_face", "move_type": mt, "faces": faces}
    dist = block.get("distance")
    if mt == "offset":
        if not isinstance(dist, (int, float)) or dist <= 0:
            raise ThinIrMappingError("RESOLVER_GAP", f"{name}: move_face(offset) requires positive distance")
        node["distance"] = float(dist)
    elif isinstance(dist, (int, float)) and dist > 0:
        node["distance"] = float(dist)
    if block.get("reverse") is True:
        node["reversed"] = True
    return node


def _var_fillet_node(feature: dict, block: dict) -> dict:
    """v0.20.0: Map IVariableFilletFeatureData2 (var_fillet) -> IR var_fillet node."""
    name = feature.get("name")
    edges = []
    for e in (block.get("edges") or []):
        if isinstance(e, dict) and _is_valid_3d_point(e.get("mid")):
            anc: dict = {"near": [float(v) for v in e["mid"][:3]]}
            if isinstance(e.get("kind"), str) and e["kind"]:
                anc["kind"] = e["kind"]
            edges.append(anc)
    radii = [float(r) for r in (block.get("radii") or []) if isinstance(r, (int, float)) and r > 0]
    if not edges:
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: var_fillet lacks edge mid anchors")
    if len(radii) < 2:
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: var_fillet requires >= 2 positive radii (got {radii})")
    return {"type": "var_fillet", "edges": edges, "radii": radii}


def _surface_revolve_node(feature: dict, block: dict) -> dict:
    """v0.19.0 + v0.23.1: Map RevolvRefSurf (surface_revolve) -> IR surface_revolve node.
    Snaps angles within 1e-5 rad of 2*pi to exact 2*pi so 360-deg revolved surfaces stay closed for Thicken."""
    ang = block.get("angle")
    if not isinstance(ang, (int, float)) or ang <= 0 or abs(float(ang) - 2.0 * math.pi) < 1e-5:
        ang = 2.0 * math.pi
    node: dict = {"type": "surface_revolve", "angle": float(ang)}
    if block.get("reverse") is True or block.get("reversed") is True:
        node["reversed"] = True
    return node


def _surface_cut_node(feature: dict, block: dict, feature_name_to_id: dict[str, str]) -> dict:
    """v0.18.4 (P0-4): Map ISurfaceCutFeatureData (SurfCut) -> IR surface_cut node."""
    name = feature.get("name")
    surf_body = block.get("surface_body")
    sid = feature_name_to_id.get(surf_body) if isinstance(surf_body, str) else None
    if not sid:
        pfs = [p for p in (block.get("parent_features") or []) if isinstance(p, str)]
        sid = next((feature_name_to_id[p] for p in pfs if p in feature_name_to_id), None)
    if not sid:
        raise ThinIrMappingError(
            "RESOLVER_GAP",
            f"{name}: surface_cut lacks mapped parent surface node (surface_body={surf_body!r})")
    node = {"type": "surface_cut", "surface": sid}
    if block.get("flip") is True:
        node["flip"] = True
    return node


def _delete_body_node(feature: dict, block: dict, feature_name_to_id: dict[str, str]) -> dict:
    """v0.16.0 + v0.27.0: Map IDeleteBodyFeatureData -> IR delete_body node."""
    name = feature.get("name")
    pfs = [p for p in (block.get("parent_features") or []) if isinstance(p, str)]
    bids = []
    for pn in pfs:
        bid = feature_name_to_id.get(pn)
        if bid and bid not in bids:
            bids.append(bid)
    if not bids:
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: delete_body lacks mapped parent body nodes (parents={pfs})")
    node = {"type": "delete_body", "bodies": bids}
    if block.get("keep_bodies") is True:
        node["keep_bodies"] = True
    b_anchors = _compact_body_anchors(block.get("body_anchors"))
    if b_anchors:
        node["body_anchors"] = b_anchors
    return node


def _thin_fields(feature: dict, block: dict) -> dict:
    if block.get("thin") is not True:
        if any(field in block for field in _THIN_FIELDS):
            raise ThinIrMappingError(
                "RESOLVER_GAP", f"{feature.get('name')}: inconsistent thin fields without thin=true")
        return {}
    return {field: copy.deepcopy(block[field]) for field in _THIN_FIELDS if field in block}


_DATUM_AXIS_INDEX = {"right": 0, "top": 1, "front": 2}


def _apply_extrude_from_condition(sketch_node: dict, extrude_block: dict, feature_name: str) -> None:
    """Shift sketch_node's plane along its normal when an extrude uses a non-sketch-plane
    From condition (offset, parallel surface/plane, or vertex).
    Verified on SW2024 SP4: FromOffsetReverse=False shifts along +sketch_normal (xdir x ydir);
    FromOffsetReverse=True shifts along -sketch_normal.
    """
    from_type = extrude_block.get("from_type")
    if not from_type or from_type == "sketch_plane":
        return
    frame = sketch_node.get("frame") or {}
    origin = frame.get("origin")
    xdir = frame.get("xdir")
    ydir = frame.get("ydir")
    if not (isinstance(origin, list) and isinstance(xdir, list) and isinstance(ydir, list)):
        return
    nx = xdir[1] * ydir[2] - xdir[2] * ydir[1]
    ny = xdir[2] * ydir[0] - xdir[0] * ydir[2]
    nz = xdir[0] * ydir[1] - xdir[1] * ydir[0]
    nlen = (nx * nx + ny * ny + nz * nz) ** 0.5
    if nlen < 1e-9:
        return
    nx, ny, nz = nx / nlen, ny / nlen, nz / nlen

    delta = None
    if from_type == "offset":
        # v0.9.5: Do NOT shift sketch.ref/frame for from_type='offset'.
        # Verified on SW2026 Wheel n11 (Right Plane) & wheel03 n16 (Top Plane): both spoke bosses
        # (from_offset=0.17, up_to_surface) must stay on their canonical datum plane to match EXACT.
        # Only from_type='surface' (and 'vertex') are safely shifted to the start plane.
        return
    elif from_type == "surface":
        pt = extrude_block.get("from_plane_point")
        pn = extrude_block.get("from_plane_normal")
        if not (isinstance(pt, list) and len(pt) == 3):
            raise ThinIrMappingError(
                "RESOLVER_GAP", f"{feature_name}: from_type='surface' lacks from_plane_point")
        if isinstance(pn, list) and len(pn) == 3:
            plen = (pn[0] ** 2 + pn[1] ** 2 + pn[2] ** 2) ** 0.5
            if plen < 1e-9 or abs((nx * pn[0] + ny * pn[1] + nz * pn[2]) / plen) < 0.999:
                raise ThinIrMappingError(
                    "RESOLVER_GAP", f"{feature_name}: non-parallel from_type='surface' cannot be lowered to planar sketch offset")
        delta = (pt[0] - origin[0]) * nx + (pt[1] - origin[1]) * ny + (pt[2] - origin[2]) * nz
    elif from_type == "vertex":
        pt = extrude_block.get("from_point")
        if not (isinstance(pt, list) and len(pt) == 3):
            raise ThinIrMappingError("RESOLVER_GAP", f"{feature_name}: from_type='vertex' lacks from_point")
        delta = (pt[0] - origin[0]) * nx + (pt[1] - origin[1]) * ny + (pt[2] - origin[2]) * nz
    else:
        return

    if abs(delta) < 1e-9:
        return
    new_origin = [float(origin[0]) + delta * nx,
                  float(origin[1]) + delta * ny,
                  float(origin[2]) + delta * nz]
    frame["origin"] = new_origin
    ref = sketch_node.get("ref") or {}
    datum = ref.get("datum")
    if datum in _DATUM_AXIS_INDEX:
        ref["offset"] = new_origin[_DATUM_AXIS_INDEX[datum]]
    elif isinstance(ref.get("plane"), dict) and isinstance(ref["plane"].get("origin"), list):
        ref["plane"]["origin"] = list(new_origin)
    elif isinstance(ref.get("face"), dict) and isinstance(ref["face"].get("near"), list):
        ref["face"]["near"] = list(new_origin)


def _sketch_node(feature: dict, node_id: str, read_sketch) -> dict:
    name = feature.get("name")
    detail = read_sketch(name)
    if not isinstance(detail, dict):
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: sketch detail is not an object")
    plane = detail.get("plane")
    sketch = detail.get("sketch")
    if not isinstance(plane, dict) or not isinstance(sketch, dict):
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: sketch detail lacks plane/sketch")
    datum = _DATUMS.get(plane.get("ref"))
    frame = plane.get("frame")
    segments = sketch.get("segments")
    if not isinstance(frame, dict) or not all(
            isinstance(frame.get(key), list) and len(frame[key]) == 3
            for key in ("origin", "xdir", "ydir")):
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: complete sketch frame is required")
    if not isinstance(segments, list) or not segments:
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: full sketch segments are required")

    # Verify the actual frame normal against the named cardinal datum so legacy artifacts whose
    # ReadSketchPlane snapped a slightly tilted wall (e.g. 0.3 deg) to Top/Front/Right Plane do not
    # collapse into an axis-aligned datum plane.
    datum_rejected_by_normal = False
    if datum is not None and datum in _DATUM_AXIS_INDEX:
        xd = frame["xdir"]
        yd = frame["ydir"]
        nx = xd[1] * yd[2] - xd[2] * yd[1]
        ny = xd[2] * yd[0] - xd[0] * yd[2]
        nz = xd[0] * yd[1] - xd[1] * yd[0]
        nlen = math.sqrt(nx * nx + ny * ny + nz * nz)
        if nlen > 1e-9:
            n_vec = (nx / nlen, ny / nlen, nz / nlen)
            if abs(n_vec[_DATUM_AXIS_INDEX[datum]]) < 0.999999:
                datum = None
                datum_rejected_by_normal = True

    if datum is not None:
        ref = {"datum": datum}
        if "offset" in plane:
            ref["offset"] = plane["offset"]
    elif plane.get("support_kind") == "ref_plane":
        # v0.26.1: Tilted RefPlane (swSelDATUMPLANES) -> emit ref.plane (CreatePlaneFixed2)
        # instead of ref.face (which fails resolve_face_by_anchor when no solid body exists yet).
        ref = {
            "plane": {
                "origin": list(frame["origin"]),
                "xdir": list(frame["xdir"]),
                "ydir": list(frame["ydir"]),
            }
        }
    else:
        # Non-axis-aligned planar face support:
        # 1) Prefer exact face_anchor from IFace2.GetClosestPointOn (with kind='plane').
        # 2) If a legacy artifact mis-labeled a tilted wall as a cardinal datum, project the 2D
        #    sketch segment midpoint into world coords via frame (with kind='plane').
        # 3) Otherwise preserve the legacy v0.8.0 {"face": {"near": plane["origin"]}} contract.
        fa = plane.get("face_anchor")
        if (
            isinstance(fa, list)
            and len(fa) == 3
            and all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)) for v in fa)
        ):
            ref = {"face": {"near": [float(fa[0]), float(fa[1]), float(fa[2])], "kind": "plane"}}
        elif datum_rejected_by_normal:
            us: list[float] = []
            vs: list[float] = []
            for seg in segments:
                if not isinstance(seg, dict):
                    continue
                for uk, vk in (("x1", "y1"), ("x2", "y2"), ("cx", "cy"), ("x", "y")):
                    uv = seg.get(uk)
                    vv = seg.get(vk)
                    if (
                        isinstance(uv, (int, float)) and not isinstance(uv, bool) and math.isfinite(float(uv))
                        and isinstance(vv, (int, float)) and not isinstance(vv, bool) and math.isfinite(float(vv))
                    ):
                        us.append(float(uv))
                        vs.append(float(vv))
            if us and vs:
                u_mid = 0.5 * (min(us) + max(us))
                v_mid = 0.5 * (min(vs) + max(vs))
                fo = frame["origin"]
                xd = frame["xdir"]
                yd = frame["ydir"]
                near_pt = [
                    float(fo[0]) + u_mid * float(xd[0]) + v_mid * float(yd[0]),
                    float(fo[1]) + u_mid * float(xd[1]) + v_mid * float(yd[1]),
                    float(fo[2]) + u_mid * float(xd[2]) + v_mid * float(yd[2]),
                ]
            elif isinstance(plane.get("origin"), list) and len(plane["origin"]) == 3:
                near_pt = [float(plane["origin"][0]), float(plane["origin"][1]), float(plane["origin"][2])]
            else:
                near_pt = [float(frame["origin"][0]), float(frame["origin"][1]), float(frame["origin"][2])]
            ref = {"face": {"near": near_pt, "kind": "plane"}}
        elif isinstance(plane.get("origin"), list) and len(plane["origin"]) == 3:
            ref = {"face": {"near": list(plane["origin"])}}
        else:
            raise ThinIrMappingError(
                "RESOLVER_GAP", f"{name}: non-canonical sketch support {plane.get('ref')!r}")

    profile = [_profile_primitive(segment, name) for segment in segments]
    node_out = {
        "id": node_id,
        "type": "sketch",
        "ref": ref,
        "frame": copy.deepcopy(frame),
        "profile": profile,
    }
    intent_raw = detail.get("intent_extraction_summary")
    rels_raw = detail.get("relations")
    dims_raw = detail.get("driving_dimensions")
    if isinstance(intent_raw, dict) or isinstance(rels_raw, list) or isinstance(dims_raw, list):
        _attach_sketch_design_intent(node_out, detail)
    return node_out


_PHASE8_LINEAR_TOL_M = 1e-5
_PHASE8_ANGLE_TOL_RAD = 1e-4
_PHASE8_CONSTRAINT_TYPES = frozenset({
    "coincident", "tangent", "horizontal", "vertical", "parallel", "perpendicular",
    "equal_length", "equal_radius", "equal", "concentric", "collinear",
    "midpoint", "point_on", "symmetric", "fix",
})
_PHASE8_DIM_TYPES = frozenset({
    "length", "radius", "diameter", "distance",
    "horizontal_distance", "vertical_distance", "line_distance", "angle",
})
_PHASE8_POINT_ROLES = frozenset({
    "whole", "start", "end", "center", "mid",
    "left_tangent", "right_tangent", "top_tangent", "bottom_tangent",
})


def _p8_line_geom(prim: dict):
    if not isinstance(prim, dict) or prim.get("kind") != "line":
        return None
    try:
        x1, y1, x2, y2 = float(prim["x1"]), float(prim["y1"]), float(prim["x2"]), float(prim["y2"])
    except (KeyError, TypeError, ValueError):
        return None
    dx, dy = x2 - x1, y2 - y1
    ln = math.hypot(dx, dy)
    if ln <= 1e-12:
        return None
    return (x1, y1, x2, y2, dx / ln, dy / ln, ln)


def _p8_circle_geom(prim: dict):
    if not isinstance(prim, dict) or prim.get("kind") not in ("circle", "arc"):
        return None
    try:
        cx, cy = float(prim["cx"]), float(prim["cy"])
        if prim.get("kind") == "circle":
            r = float(prim["diameter"]) / 2.0 if prim.get("diameter") is not None else float(prim["radius"])
        else:
            if prim.get("radius") is not None:
                r = float(prim["radius"])
            else:
                r = math.hypot(float(prim["x1"]) - cx, float(prim["y1"]) - cy)
    except (KeyError, TypeError, ValueError):
        return None
    if r <= 0.0:
        return None
    return (cx, cy, r)


def _p8_point_2d(prim: dict | None, role: str, *, is_origin: bool = False):
    if is_origin:
        return (0.0, 0.0)
    if not isinstance(prim, dict):
        return None
    kind = prim.get("kind")
    try:
        if role == "start" and kind in ("line", "arc"):
            return (float(prim["x1"]), float(prim["y1"]))
        if role == "end" and kind in ("line", "arc"):
            return (float(prim["x2"]), float(prim["y2"]))
        if role == "center" and kind in ("circle", "arc", "ellipse"):
            return (float(prim["cx"]), float(prim["cy"]))
        if role == "mid" and kind == "line":
            return (0.5 * (float(prim["x1"]) + float(prim["x2"])), 0.5 * (float(prim["y1"]) + float(prim["y2"])))
    except (KeyError, TypeError, ValueError):
        return None
    return None


def _p8_point_to_line_dist(pt: tuple[float, float], lg) -> float:
    return abs((pt[0] - lg[0]) * lg[5] - (pt[1] - lg[1]) * lg[4])


def _p8_constraint_consistent(ctype: str, resolved: list[tuple[bool, dict | None, str]]) -> bool:
    """Mirror CrossCAD-IR v1.4.3 SKETCH_INTENT_DRIFT checks (frozen 1e-5 m / 1e-4 rad)."""
    tol = _PHASE8_LINEAR_TOL_M
    atol = _PHASE8_ANGLE_TOL_RAD
    if ctype == "horizontal":
        if len(resolved) == 1:
            lg = _p8_line_geom(resolved[0][1])
            return lg is not None and abs(lg[3] - lg[1]) <= tol
        if len(resolved) == 2:
            p1 = _p8_point_2d(resolved[0][1], resolved[0][2], is_origin=resolved[0][0])
            p2 = _p8_point_2d(resolved[1][1], resolved[1][2], is_origin=resolved[1][0])
            return p1 is not None and p2 is not None and abs(p2[1] - p1[1]) <= tol
        return False
    if ctype == "vertical":
        if len(resolved) == 1:
            lg = _p8_line_geom(resolved[0][1])
            return lg is not None and abs(lg[2] - lg[0]) <= tol
        if len(resolved) == 2:
            p1 = _p8_point_2d(resolved[0][1], resolved[0][2], is_origin=resolved[0][0])
            p2 = _p8_point_2d(resolved[1][1], resolved[1][2], is_origin=resolved[1][0])
            return p1 is not None and p2 is not None and abs(p2[0] - p1[0]) <= tol
        return False
    if ctype == "coincident":
        if len(resolved) != 2:
            return False
        p1 = _p8_point_2d(resolved[0][1], resolved[0][2], is_origin=resolved[0][0])
        p2 = _p8_point_2d(resolved[1][1], resolved[1][2], is_origin=resolved[1][0])
        return p1 is not None and p2 is not None and math.hypot(p1[0] - p2[0], p1[1] - p2[1]) <= tol
    if ctype == "point_on":
        if len(resolved) != 2:
            return False
        pt = _p8_point_2d(resolved[0][1], resolved[0][2], is_origin=resolved[0][0])
        lg = _p8_line_geom(resolved[1][1])
        cg = _p8_circle_geom(resolved[1][1])
        if pt is None:
            return False
        if lg is not None:
            return _p8_point_to_line_dist(pt, lg) <= tol
        if cg is not None:
            return abs(math.hypot(pt[0] - cg[0], pt[1] - cg[1]) - cg[2]) <= tol
        return False
    if ctype == "concentric":
        if len(resolved) != 2:
            return False
        c1 = _p8_point_2d(resolved[0][1], "center" if resolved[0][2] == "whole" else resolved[0][2], is_origin=resolved[0][0])
        c2 = _p8_point_2d(resolved[1][1], "center" if resolved[1][2] == "whole" else resolved[1][2], is_origin=resolved[1][0])
        return c1 is not None and c2 is not None and math.hypot(c1[0] - c2[0], c1[1] - c2[1]) <= tol
    if ctype == "parallel":
        if len(resolved) != 2:
            return False
        l1, l2 = _p8_line_geom(resolved[0][1]), _p8_line_geom(resolved[1][1])
        return l1 is not None and l2 is not None and abs(l1[4] * l2[5] - l1[5] * l2[4]) <= atol
    if ctype == "perpendicular":
        if len(resolved) != 2:
            return False
        l1, l2 = _p8_line_geom(resolved[0][1]), _p8_line_geom(resolved[1][1])
        return l1 is not None and l2 is not None and abs(l1[4] * l2[4] + l1[5] * l2[5]) <= atol
    if ctype == "collinear":
        if len(resolved) != 2:
            return False
        l1, l2 = _p8_line_geom(resolved[0][1]), _p8_line_geom(resolved[1][1])
        return (
            l1 is not None and l2 is not None
            and abs(l1[4] * l2[5] - l1[5] * l2[4]) <= atol
            and _p8_point_to_line_dist((l2[0], l2[1]), l1) <= tol
        )
    if ctype == "midpoint":
        if len(resolved) != 2:
            return False
        pt = _p8_point_2d(resolved[0][1], resolved[0][2], is_origin=resolved[0][0])
        lg = _p8_line_geom(resolved[1][1])
        if pt is None or lg is None:
            return False
        mx, my = 0.5 * (lg[0] + lg[2]), 0.5 * (lg[1] + lg[3])
        return math.hypot(pt[0] - mx, pt[1] - my) <= tol
    if ctype == "equal_length":
        if len(resolved) < 2:
            return False
        lgs = [_p8_line_geom(r[1]) for r in resolved]
        return all(g is not None for g in lgs) and (max(g[6] for g in lgs) - min(g[6] for g in lgs)) <= tol
    if ctype == "equal_radius":
        if len(resolved) < 2:
            return False
        cgs = [_p8_circle_geom(r[1]) for r in resolved]
        return all(g is not None for g in cgs) and (max(g[2] for g in cgs) - min(g[2] for g in cgs)) <= tol
    if ctype == "tangent":
        if len(resolved) != 2:
            return False
        l1, l2 = _p8_line_geom(resolved[0][1]), _p8_line_geom(resolved[1][1])
        c1, c2 = _p8_circle_geom(resolved[0][1]), _p8_circle_geom(resolved[1][1])
        if l1 is not None and c2 is not None:
            return abs(_p8_point_to_line_dist((c2[0], c2[1]), l1) - c2[2]) <= tol
        if c1 is not None and l2 is not None:
            return abs(_p8_point_to_line_dist((c1[0], c1[1]), l2) - c1[2]) <= tol
        if c1 is not None and c2 is not None:
            cd = math.hypot(c1[0] - c2[0], c1[1] - c2[1])
            return min(abs(cd - (c1[2] + c2[2])), abs(cd - abs(c1[2] - c2[2]))) <= tol
        return False
    if ctype == "symmetric":
        if len(resolved) != 3:
            return False
        ax = _p8_line_geom(resolved[2][1])
        p1 = _p8_point_2d(resolved[0][1], resolved[0][2], is_origin=resolved[0][0])
        p2 = _p8_point_2d(resolved[1][1], resolved[1][2], is_origin=resolved[1][0])
        if ax is None or p1 is None or p2 is None:
            return False
        vx, vy = p1[0] - ax[0], p1[1] - ax[1]
        proj = vx * ax[4] + vy * ax[5]
        fx, fy = ax[0] + proj * ax[4], ax[1] + proj * ax[5]
        return math.hypot(2.0 * fx - p1[0] - p2[0], 2.0 * fy - p1[1] - p2[1]) <= tol
    if ctype == "fix":
        return len(resolved) >= 1
    return True


def _p8_dim_consistent(dtype: str, fval: float, resolved: list[tuple[bool, dict | None, str]]) -> bool:
    tol = _PHASE8_LINEAR_TOL_M
    atol = _PHASE8_ANGLE_TOL_RAD
    if dtype == "length" and len(resolved) == 1:
        lg = _p8_line_geom(resolved[0][1])
        return lg is not None and abs(lg[6] - fval) <= tol
    if dtype == "radius" and len(resolved) == 1:
        cg = _p8_circle_geom(resolved[0][1])
        return cg is not None and abs(cg[2] - fval) <= tol
    if dtype == "diameter" and len(resolved) == 1:
        cg = _p8_circle_geom(resolved[0][1])
        return cg is not None and abs(2.0 * cg[2] - fval) <= tol
    if dtype in ("distance", "horizontal_distance", "vertical_distance") and len(resolved) == 2:
        r0_wl = (not resolved[0][0]) and isinstance(resolved[0][1], dict) and resolved[0][1].get("kind") == "line" and resolved[0][2] == "whole"
        r1_wl = (not resolved[1][0]) and isinstance(resolved[1][1], dict) and resolved[1][1].get("kind") == "line" and resolved[1][2] == "whole"
        if r0_wl or r1_wl:
            return False
        p1 = _p8_point_2d(resolved[0][1], resolved[0][2], is_origin=resolved[0][0])
        p2 = _p8_point_2d(resolved[1][1], resolved[1][2], is_origin=resolved[1][0])
        if p1 is None or p2 is None:
            return False
        if dtype == "distance":
            m = math.hypot(p1[0] - p2[0], p1[1] - p2[1])
        elif dtype == "horizontal_distance":
            m = abs(p1[0] - p2[0])
        else:
            m = abs(p1[1] - p2[1])
        return abs(m - fval) <= tol
    if dtype == "line_distance" and len(resolved) == 2:
        l1, l2 = _p8_line_geom(resolved[0][1]), _p8_line_geom(resolved[1][1])
        if l1 is not None and l2 is not None:
            if abs(l1[4] * l2[5] - l1[5] * l2[4]) > atol:
                return False
            return abs(_p8_point_to_line_dist((l2[0], l2[1]), l1) - fval) <= tol
        lg = l1 if l1 is not None else l2
        pr = resolved[1] if l1 is not None else resolved[0]
        pt = _p8_point_2d(pr[1], pr[2], is_origin=pr[0])
        return lg is not None and pt is not None and abs(_p8_point_to_line_dist(pt, lg) - fval) <= tol
    if dtype == "angle" and len(resolved) == 2:
        l1, l2 = _p8_line_geom(resolved[0][1]), _p8_line_geom(resolved[1][1])
        if l1 is None or l2 is None:
            return False
        dot = max(-1.0, min(1.0, l1[4] * l2[4] + l1[5] * l2[5]))
        ang = math.acos(dot)
        return abs(ang - fval) <= atol or abs((math.pi - ang) - fval) <= atol
    return False


def _attach_sketch_design_intent(node_out: dict, detail: dict) -> None:
    """Attach Phase 8 v1.4.3 eid/constraints/dimensions/intent_summary with frozen 1e-5 m / 1e-4 rad drift guard."""
    profile = node_out.get("profile") or []
    by_eid: dict[str, dict] = {}
    for idx, prim in enumerate(profile):
        if isinstance(prim, dict):
            eid = str(prim.get("eid") or f"e{idx + 1}")
            prim["eid"] = eid
            by_eid[eid] = prim

    def _resolve_refs(refs_raw) -> list[tuple[bool, dict | None, str]] | None:
        if not isinstance(refs_raw, list) or not refs_raw:
            return None
        out = []
        for r in refs_raw:
            if not isinstance(r, dict):
                return None
            eid = str(r.get("eid") or "")
            role = str(r.get("point") or "whole")
            if role not in _PHASE8_POINT_ROLES:
                return None
            if eid == "@origin":
                out.append((True, None, role))
            elif eid in by_eid:
                out.append((False, by_eid[eid], role))
            else:
                return None
        return out

    ext_sum = detail.get("intent_extraction_summary") if isinstance(detail.get("intent_extraction_summary"), dict) else {}
    src_c = int(ext_sum.get("source_constraint_count") if ext_sum.get("source_constraint_count") is not None else len(detail.get("relations") or []))
    src_d = int(ext_sum.get("source_dimension_count") if ext_sum.get("source_dimension_count") is not None else len(detail.get("driving_dimensions") or []))
    dropped_ext = int(ext_sum.get("dropped_external_relations") or 0)
    dropped_unsup = int(ext_sum.get("dropped_unsupported_anchors") or 0)
    dropped_dc = 0
    dropped_dd = 0

    out_constraints: list[dict] = []
    for rel in (detail.get("relations") or []):
        if not isinstance(rel, dict):
            dropped_dc += 1
            continue
        ctype = str(rel.get("type") or "").strip().lower()
        refs = rel.get("refs")
        if ctype not in _PHASE8_CONSTRAINT_TYPES:
            dropped_dc += 1
            continue
        resolved = _resolve_refs(refs)
        if resolved is None or not _p8_constraint_consistent(ctype, resolved):
            dropped_dc += 1
            continue
        out_constraints.append({
            "type": ctype,
            "refs": [copy.deepcopy(r) for r in refs],
        })

    out_dims: list[dict] = []
    for dim in (detail.get("driving_dimensions") or []):
        if not isinstance(dim, dict):
            dropped_dd += 1
            continue
        dtype = str(dim.get("type") or "").strip().lower()
        unit = str(dim.get("unit") or ("rad" if dtype == "angle" else "m"))
        val = dim.get("value")
        refs = dim.get("refs")
        if dtype not in _PHASE8_DIM_TYPES or not isinstance(val, (int, float)) or float(val) <= 0.0:
            dropped_dd += 1
            continue
        if (dtype == "angle" and unit != "rad") or (dtype != "angle" and unit != "m"):
            dropped_dd += 1
            continue
        resolved = _resolve_refs(refs)
        if resolved is None or not _p8_dim_consistent(dtype, float(val), resolved):
            dropped_dd += 1
            continue
        d_entry: dict = {
            "type": dtype,
            "value": float(val),
            "unit": unit,
            "refs": [copy.deepcopy(r) for r in refs],
            "driving": True,
        }
        if isinstance(dim.get("name"), str) and dim["name"]:
            d_entry["name"] = dim["name"]
        pos = dim.get("position")
        if isinstance(pos, list) and len(pos) >= 2 and all(isinstance(v, (int, float)) for v in pos[:2]):
            d_entry["position"] = [float(pos[0]), float(pos[1])]
        out_dims.append(d_entry)

    # Preserve exact accounting: src_d <= n_d + drop_dd + drop_ext
    summary = {
        "source_is_fully_defined": bool(ext_sum.get("source_is_fully_defined", detail.get("is_fully_defined", False))),
        "source_constraint_count": src_c,
        "source_dimension_count": src_d,
        "exported_constraint_count": len(out_constraints),
        "exported_dimension_count": len(out_dims),
        "dropped_external_relations": dropped_ext,
        "dropped_drift_constraints": dropped_dc,
        "dropped_drift_dimensions": dropped_dd,
    }
    if dropped_unsup > 0:
        summary["dropped_unsupported_anchors"] = dropped_unsup

    node_out["sketch_mode"] = "hybrid"
    if out_constraints:
        node_out["constraints"] = out_constraints
    if out_dims:
        node_out["dimensions"] = out_dims
    node_out["intent_summary"] = summary


def _profile_primitive(segment, sketch_name: str) -> dict:
    if not isinstance(segment, dict):
        raise ThinIrMappingError("RESOLVER_GAP", f"{sketch_name}: sketch segment is not an object")
    source_kind = segment.get("kind")
    if source_kind == "arc/circle":
        kind = "circle" if "x1" not in segment else "arc"
    elif source_kind in ("line", "ellipse", "spline"):
        kind = source_kind
    else:
        raise ThinIrMappingError(
            "VOCABULARY_GAP", f"{sketch_name}: unsupported sketch segment {source_kind!r}")

    if kind == "line":
        fields = ("x1", "y1", "x2", "y2")
    elif kind == "circle":
        fields = ("cx", "cy")
    elif kind == "arc":
        fields = ("cx", "cy", "x1", "y1", "x2", "y2", "dir")
    elif kind == "ellipse":
        fields = ("cx", "cy", "x1", "y1", "x2", "y2")
    else:
        # Wave S5-D (v0.15.3): Prefer exact B-Spline control_points_2d + order + knots when exported by v0.15.2+ reader.
        cp2d = segment.get("control_points_2d")
        order = segment.get("order")
        knots = segment.get("knots")
        if (isinstance(cp2d, list) and len(cp2d) >= 4 and len(cp2d) % 2 == 0
                and isinstance(order, int) and order >= 2
                and isinstance(knots, list) and len(knots) >= order):
            n_cp = len(cp2d) // 2
            cp2d_out = copy.deepcopy(cp2d)
            weights_out = None
            raw_w = segment.get("weights")
            if isinstance(raw_w, list) and len(raw_w) == n_cp and all(isinstance(w, (int, float)) and float(w) > 0 for w in raw_w):
                weights_out = [float(w) for w in raw_w]
            elif segment.get("dimension") == 4:
                raw_cp4 = segment.get("control_points")
                if isinstance(raw_cp4, list) and len(raw_cp4) == 4 * n_cp:
                    weights_out = [float(raw_cp4[4 * i + 3]) for i in range(n_cp)]
                    # Guard against older pre-v0.26.8 cache where cp2d held homogeneous [x*w, y*w]
                    cp2d_out = []
                    for i in range(n_cp):
                        w = weights_out[i] if abs(weights_out[i]) > 1e-12 else 1.0
                        cp2d_out.append(float(raw_cp4[4 * i]) / w)
                        cp2d_out.append(float(raw_cp4[4 * i + 1]) / w)
            primitive = {
                "kind": "spline",
                "control_points": cp2d_out,
                "order": int(order),
                "knots": copy.deepcopy(knots),
            }
            if weights_out is not None and any(abs(w - 1.0) > 1e-6 for w in weights_out):
                primitive["weights"] = weights_out
            if segment.get("periodic") is True:
                primitive["periodic"] = True
            if segment.get("construction") is True:
                primitive["construction"] = True
            return primitive
        fields = ("points",)
    primitive = {"kind": kind}
    for field in fields:
        if field not in segment:
            raise ThinIrMappingError(
                "RESOLVER_GAP", f"{sketch_name}: {source_kind} lacks required field {field}")
        primitive[field] = copy.deepcopy(segment[field])
    if kind == "circle":
        if "radius" not in segment:
            raise ThinIrMappingError(
                "RESOLVER_GAP", f"{sketch_name}: full circle lacks radius")
        primitive["diameter"] = 2.0 * segment["radius"]
    elif kind == "spline" and "points" in primitive and isinstance(primitive["points"], list):
        pts = primitive["points"]
        is_closed = segment.get("closed") is True
        if len(pts) >= 8 and len(pts) % 2 == 0:
            dx_c = float(pts[-2]) - float(pts[0])
            dy_c = float(pts[-1]) - float(pts[1])
            if (dx_c * dx_c + dy_c * dy_c) ** 0.5 < 1e-6:
                is_closed = True
                primitive["points"] = pts[:-2]
        if is_closed and len(primitive["points"]) >= 6 and len(primitive["points"]) % 2 == 0:
            primitive["closed"] = True
    if segment.get("construction") is True:
        primitive["construction"] = True
    return primitive


def _resolve_named_ref_axis(axis_name: str, sketch_node: dict, ref_axes_by_name: dict | None):
    """Resolve a localized/named RefAxis into canonical {datums:[d1,d2]} or 2D sketch {x1,y1,x2,y2}."""
    if not isinstance(ref_axes_by_name, dict) or axis_name not in ref_axes_by_name:
        return axis_name
    ra = ref_axes_by_name[axis_name]
    o = ra.get("origin")
    d = ra.get("direction")
    if not (isinstance(o, list) and len(o) >= 3 and isinstance(d, list) and len(d) >= 3):
        return axis_name
    ox, oy, oz = float(o[0]), float(o[1]), float(o[2])
    dx, dy, dz = float(d[0]), float(d[1]), float(d[2])
    mag = (dx * dx + dy * dy + dz * dz) ** 0.5
    if mag < 1e-12:
        return axis_name
    dx, dy, dz = dx / mag, dy / mag, dz / mag
    # Distance from world origin to the axis line: ||o x d||
    cx = oy * dz - oz * dy
    cy = oz * dx - ox * dz
    cz = ox * dy - oy * dx
    dist_origin = (cx * cx + cy * cy + cz * cz) ** 0.5
    if dist_origin <= 1e-4:
        if abs(dx) >= 1.0 - 1e-4:
            return {"datums": ["top", "front"]}
        if abs(dy) >= 1.0 - 1e-4:
            return {"datums": ["front", "right"]}
        if abs(dz) >= 1.0 - 1e-4:
            return {"datums": ["top", "right"]}
    fr = sketch_node.get("frame")
    if isinstance(fr, dict) and all(isinstance(fr.get(k), list) and len(fr[k]) >= 3 for k in ("origin", "xdir", "ydir")):
        fo, fx, fy = fr["origin"], fr["xdir"], fr["ydir"]
        nx = fx[1] * fy[2] - fx[2] * fy[1]
        ny = fx[2] * fy[0] - fx[0] * fy[2]
        nz = fx[0] * fy[1] - fx[1] * fy[0]
        nm = (nx * nx + ny * ny + nz * nz) ** 0.5
        if nm > 1e-12:
            nx, ny, nz = nx / nm, ny / nm, nz / nm
            off_n = abs((ox - fo[0]) * nx + (oy - fo[1]) * ny + (oz - fo[2]) * nz)
            dot_n = abs(dx * nx + dy * ny + dz * nz)
            if off_n <= 1e-4 and dot_n <= 1e-4:
                def _proj(px: float, py: float, pz: float) -> tuple[float, float]:
                    vx, vy, vz = px - fo[0], py - fo[1], pz - fo[2]
                    return (
                        round(vx * fx[0] + vy * fx[1] + vz * fx[2], 9),
                        round(vx * fy[0] + vy * fy[1] + vz * fy[2], 9),
                    )
                x1, y1 = _proj(ox, oy, oz)
                x2, y2 = _proj(ox + 0.05 * dx, oy + 0.05 * dy, oz + 0.05 * dz)
                return {"x1": x1, "y1": y1, "x2": x2, "y2": y2}
    return axis_name


def _revolve_axis(sketch_node: dict, feature_name: str, revolve_block: dict = None, ref_axes_by_name: dict = None):
    # v0.9.16: Prefer authoritative IRevolveFeatureData2.Axis read directly by ReadRevolve
    # (solves sketches with 2+ construction lines like Part1/Part2).
    if isinstance(revolve_block, dict):
        blk_ax = revolve_block.get("axis")
        if isinstance(blk_ax, dict) and all(isinstance(blk_ax.get(k), (int, float)) for k in ("x1", "y1", "x2", "y2")):
            return {k: float(blk_ax[k]) for k in ("x1", "y1", "x2", "y2")}
        blk_ref = revolve_block.get("axis_ref")
        if isinstance(blk_ref, str) and blk_ref.strip():
            return _resolve_named_ref_axis(blk_ref.strip(), sketch_node, ref_axes_by_name)
    axes = [primitive for primitive in sketch_node["profile"]
            if primitive.get("kind") == "line" and primitive.get("construction") is True]
    if len(axes) >= 3:
        # v0.26.13: Disambiguate revolve centerline among multiple construction lines using
        # the half-plane invariant (all non-construction profile geometry must lie on one side
        # of a valid revolve axis) + longest axis-aligned centerline.
        prof_pts: list[tuple[float, float]] = []
        for prim in sketch_node["profile"]:
            if prim.get("construction") is True:
                continue
            for pxk, pyk in (("x1", "y1"), ("x2", "y2")):
                if isinstance(prim.get(pxk), (int, float)) and isinstance(prim.get(pyk), (int, float)):
                    prof_pts.append((float(prim[pxk]), float(prim[pyk])))
            if isinstance(prim.get("control_points"), list):
                cps = prim["control_points"]
                for i in range(0, len(cps) - 1, 2):
                    if isinstance(cps[i], (int, float)) and isinstance(cps[i + 1], (int, float)):
                        prof_pts.append((float(cps[i]), float(cps[i + 1])))
        valid_axes = []
        for ax in axes:
            x1, y1, x2, y2 = float(ax["x1"]), float(ax["y1"]), float(ax["x2"]), float(ax["y2"])
            dx, dy = x2 - x1, y2 - y1
            alen = (dx * dx + dy * dy) ** 0.5
            if alen < 1e-9:
                continue
            if prof_pts:
                signed = [((px - x1) * dy - (py - y1) * dx) / alen for px, py in prof_pts]
                if not (min(signed) >= -2e-4 or max(signed) <= 2e-4):
                    continue
                touches = any(abs(s) <= 2e-4 for s in signed)
            else:
                touches = False
            is_ortho = abs(dx) < 1e-6 or abs(dy) < 1e-6
            valid_axes.append((1 if is_ortho else 0, alen, 1 if touches else 0, ax))
        if len(valid_axes) == 1:
            axes = [valid_axes[0][3]]
        elif len(valid_axes) > 1:
            valid_axes.sort(key=lambda t: (t[0], t[1], t[2]), reverse=True)
            top, snd = valid_axes[0], valid_axes[1]
            if top[0] > snd[0] or top[1] >= 1.5 * snd[1]:
                axes = [top[3]]
    if len(axes) == 0:
        # v0.26.13: External RefAxis revolve (e.g. Surface-Revolve5/6 around Axis1):
        # if all non-construction profile points lie strictly on one side of x=0 (or y=0),
        # synthesize the matching sketch centerline and append it to the sketch profile.
        xs, ys = [], []
        for prim in sketch_node.get("profile") or []:
            if not isinstance(prim, dict) or prim.get("construction") is True:
                continue
            for kx, ky in (("x1", "y1"), ("x2", "y2")):
                if isinstance(prim.get(kx), (int, float)) and isinstance(prim.get(ky), (int, float)):
                    xs.append(float(prim[kx]))
                    ys.append(float(prim[ky]))
            if isinstance(prim.get("points"), list):
                pts = prim["points"]
                for pi in range(0, len(pts) - 1, 2):
                    xs.append(float(pts[pi]))
                    ys.append(float(pts[pi + 1]))
        if xs and ys:
            synth = None
            if min(xs) > 1e-5 or max(xs) < -1e-5:
                synth = {"kind": "line", "x1": 0.0, "y1": round(min(ys) - 0.005, 6), "x2": 0.0, "y2": round(max(ys) + 0.005, 6), "construction": True}
            elif min(ys) > 1e-5 or max(ys) < -1e-5:
                synth = {"kind": "line", "x1": round(min(xs) - 0.005, 6), "y1": 0.0, "x2": round(max(xs) + 0.005, 6), "y2": 0.0, "construction": True}
            if synth is not None:
                sketch_node.setdefault("profile", []).append(synth)
                axes = [synth]
    if len(axes) != 1:
        cands = [
            {k: axes_i[k] for k in ("x1", "y1", "x2", "y2")}
            for axes_i in axes
            if all(k in axes_i for k in ("x1", "y1", "x2", "y2"))
        ]
        cand_hint = f"; candidate_axes={cands}" if cands else ""
        raise ThinIrMappingError(
            "RESOLVER_GAP",
            f"{feature_name}: revolve requires exactly one construction-line axis; got {len(axes)}{cand_hint}")
    return {key: copy.deepcopy(axes[0][key]) for key in ("x1", "y1", "x2", "y2")}


def _ir_block(graph, status: str, method: str, detail=None) -> dict:
    verification = {"status": status, "method": method}
    if detail is not None:
        verification["detail"] = detail
    return {
        "ir_schema_version": IR_SCHEMA_VERSION,
        "graph": graph,
        "generator": {"kind": "deterministic", "recipe_version": RECIPE_VERSION},
        "verification": verification,
    }


def _failed_ir(reason: str, message: str, partial_nodes=None, enrichment=None) -> dict:
    pnodes = list(partial_nodes) if partial_nodes else []
    feat_hint = message.split(":", 1)[0].strip() if isinstance(message, str) and ":" in message else ""
    reverse_note = {
        "status": "gap",
        "reason": reason,
        "feature": feat_hint,
        "message": message,
        "partial_node_count": len(pnodes),
    }
    detail = {
        "reason": reason,
        "missing": [message],
        "partial_nodes": pnodes,
        "_reverse_notes": [reverse_note],
    }
    if isinstance(enrichment, dict):
        for ek, ev in enrichment.items():
            if ek not in detail:
                detail[ek] = ev
    if pnodes:
        detail["partial_graph_flags"] = {
            "auto_generated": True,
            "compensate_flipped_face_normal": True,
        }
        detail["partial_graph"] = {
            "schema_version": IR_SCHEMA_VERSION,
            "document_type": "part",
            "units": "meters",
            "auto_generated": True,
            "compensate_flipped_face_normal": True,
            "nodes": copy.deepcopy(pnodes),
        }
    return _ir_block(None, "failed", "deterministic multi-feature mapping", detail)


def _surface_planar_node(feature: dict, block: dict, ensure_curve_id) -> dict:
    """v0.25.0: Map PlanarSurface -> IR surface_planar node."""
    name = feature.get("name", "Surface-Plane")
    pfs = [p for p in (block.get("parent_features") or []) if isinstance(p, str)]
    sk_id = next((cid for pn in pfs for cid in (ensure_curve_id(pn),) if cid), None)
    if not sk_id:
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: surface_planar requires resolvable parent sketch (parents={pfs})")
    return {"type": "surface_planar", "sketch": sk_id}


def _untrim_surface_node(feature: dict, block: dict, feature_name_to_id: dict[str, str]) -> dict:
    """v0.25.0: Map UnTrimRefSurf -> IR untrim_surface node."""
    name = feature.get("name", "Surface-Untrim")
    pfs = [p for p in (block.get("parent_features") or []) if isinstance(p, str)]
    sid = next((feature_name_to_id[p] for p in pfs if p in feature_name_to_id), None)
    if not sid:
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: untrim_surface lacks mapped parent surface node (parents={pfs})")
    node: dict = {"type": "untrim_surface", "surface": sid}
    if isinstance(block.get("distance"), (int, float)) and float(block["distance"]) > 0:
        node["distance"] = float(block["distance"])
    if isinstance(block.get("merge_result"), bool):
        node["merge_result"] = block["merge_result"]
    return node


_ISO_COARSE_PITCH_MM = {
    3: 0.5, 4: 0.7, 5: 0.8, 6: 1.0, 8: 1.25, 10: 1.5, 12: 1.75, 14: 2.0,
    16: 2.0, 18: 2.5, 20: 2.5, 22: 2.5, 24: 3.0, 27: 3.0, 30: 3.5, 32: 2.0,
    33: 3.5, 36: 4.0, 39: 4.0, 42: 4.5, 45: 4.5, 48: 5.0,
}


def _cosmetic_thread_node(feature: dict, block: dict, parent_feature: dict | None = None) -> dict:
    """Map SolidWorks CosmeticThread -> Profile 1.4 cosmetic_thread node (fail-closed on missing anchors/spec)."""
    name = feature.get("name", "CosmeticThread")
    raw_face = block.get("face")
    if not isinstance(raw_face, dict):
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: cosmetic_thread requires cylindrical face anchor")
    near_pt = raw_face.get("near") or raw_face.get("point")
    if not (isinstance(near_pt, list) and len(near_pt) == 3):
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: cosmetic_thread face lacks 3D near/point anchor")
    face_anc: dict = {"kind": "cylinder", "near": [float(v) for v in near_pt[:3]]}
    cyl_r = raw_face.get("radius")
    if isinstance(cyl_r, (int, float)) and float(cyl_r) > 0:
        face_anc["radius"] = float(cyl_r)

    dims = feature.get("dimensions") or []
    d_diam = None
    d_depth = None
    for d in dims:
        if not isinstance(d, dict):
            continue
        dn = str(d.get("name") or "")
        dv = d.get("value_si")
        if not (isinstance(dv, (int, float)) and float(dv) > 0):
            continue
        if dn.upper().startswith("D2@") and d_diam is None:
            d_diam = float(dv)
        elif dn.upper().startswith("D1@") and d_depth is None:
            d_depth = float(dv)

    callout = str(block.get("callout") or "").strip()
    designation = None
    major_d = None
    pitch = None
    m_full = re.search(r"M\s*(\d+(?:\.\d+)?)\s*[xX×]\s*(\d+(?:\.\d+)?)", callout)
    m_nom = re.search(r"M\s*(\d+(?:\.\d+)?)", callout)
    if m_full:
        mm_d = float(m_full.group(1))
        mm_p = float(m_full.group(2))
        major_d = mm_d / 1000.0
        pitch = mm_p / 1000.0
        designation = f"M{m_full.group(1)}x{m_full.group(2)}"
    else:
        raw_d = block.get("diameter") or d_diam or (2.0 * float(cyl_r) if isinstance(cyl_r, (int, float)) and float(cyl_r) > 0 else None)
        if m_nom:
            mm_d = float(m_nom.group(1))
            major_d = mm_d / 1000.0
        elif isinstance(raw_d, (int, float)) and float(raw_d) > 0:
            major_d = float(raw_d)
            mm_d = major_d * 1000.0
        else:
            raise ThinIrMappingError("RESOLVER_GAP", f"{name}: cosmetic_thread lacks major diameter or callout")
        mm_key = int(round(mm_d))
        if abs(mm_d - mm_key) <= 0.1 and mm_key in _ISO_COARSE_PITCH_MM:
            mm_p = _ISO_COARSE_PITCH_MM[mm_key]
            pitch = mm_p / 1000.0
            d_lbl = str(mm_key)
            p_lbl = ("%g" % mm_p)
            designation = f"M{d_lbl}x{p_lbl}"
        else:
            raise ThinIrMappingError("RESOLVER_GAP", f"{name}: cosmetic_thread callout {callout!r} lacks explicit pitch")

    placement = block.get("placement")
    if placement not in ("external", "internal"):
        if isinstance(parent_feature, dict) and isinstance(parent_feature.get("extrude"), dict):
            op = parent_feature["extrude"].get("operation")
            if op == "cut":
                placement = "internal"
            elif op == "boss":
                placement = "external"
        if placement not in ("external", "internal") and isinstance(cyl_r, (int, float)) and float(cyl_r) > 0:
            placement = "internal" if major_d > 2.0 * float(cyl_r) + 1e-5 else "external"
    if placement not in ("external", "internal"):
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: cosmetic_thread placement (internal/external) is ambiguous")

    through = block.get("through") is True
    blind_depth = block.get("blind_depth")
    if not isinstance(blind_depth, (int, float)) or float(blind_depth) <= 0:
        blind_depth = d_depth
    if through and isinstance(blind_depth, (int, float)) and float(blind_depth) > 0:
        through = False

    node: dict = {
        "type": "cosmetic_thread",
        "placement": placement,
        "face": face_anc,
        "standard": "ISO_METRIC",
        "designation": designation,
        "major_diameter": round(float(major_d), 9),
        "pitch": round(float(pitch), 9),
        "handedness": "right",
    }
    if through:
        node["through"] = True
    elif isinstance(blind_depth, (int, float)) and float(blind_depth) > 0:
        raw_sf = block.get("start_face")
        if not isinstance(raw_sf, dict):
            raise ThinIrMappingError("RESOLVER_GAP", f"{name}: blind cosmetic_thread requires planar start_face anchor")
        sf_near = raw_sf.get("near") or raw_sf.get("point")
        if not (isinstance(sf_near, list) and len(sf_near) == 3):
            raise ThinIrMappingError("RESOLVER_GAP", f"{name}: blind cosmetic_thread start_face lacks 3D near/point anchor")
        sf_anc: dict = {"kind": "plane", "near": [float(v) for v in sf_near[:3]]}
        sf_dir = raw_sf.get("dir") or raw_sf.get("normal")
        if isinstance(sf_dir, list) and len(sf_dir) == 3:
            sf_anc["dir"] = [float(v) for v in sf_dir[:3]]
        node["start_face"] = sf_anc
        node["depth"] = round(float(blind_depth), 9)
    else:
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: cosmetic_thread requires through=true or positive depth")
    return node


def _draft_node(feature: dict, block: dict) -> dict:
    """v0.25.0 + v0.26.8: Map Draft -> IR draft node (supports plane datum normalization and face_anchors)."""
    name = feature.get("name", "Draft")
    ang = block.get("angle_deg")
    plane = block.get("plane")
    if isinstance(plane, str) and plane.strip():
        plane = plane.strip()
    elif isinstance(block.get("parent_features"), list):
        for pf in block["parent_features"]:
            if isinstance(pf, str) and pf.strip() in _DATUMS:
                plane = _DATUMS[pf.strip()]
                break
    faces = block.get("faces") or _extract_face_anchor_list(block.get("face_anchors")) or block.get("face_indices")
    if not (isinstance(ang, (int, float)) and 0 < float(ang) < 90.0 and isinstance(plane, str) and plane.strip() and faces):
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: draft requires angle_deg, neutral plane, and face references")
    node: dict = {"type": "draft", "plane": plane.strip(), "angle_deg": float(ang)}
    if block.get("faces"):
        node["faces"] = block["faces"]
    elif _extract_face_anchor_list(block.get("face_anchors")):
        node["faces"] = _extract_face_anchor_list(block.get("face_anchors"))
    else:
        node["face_indices"] = block["face_indices"]
    if block.get("reverse") is True:
        node["reverse"] = True
    return node


def _split_body_node(
    feature: dict,
    block: dict,
    feature_name_to_id: dict[str, str],
    ensure_curve_or_sketch_id=None,
) -> dict:
    """v0.25.0 + v0.26.8 + v0.26.13: Map Split -> IR split_body node (emits referenced sketch tools and normalizes datum planes/parent IDs)."""
    name = feature.get("name", "Split")
    raw_tools = block.get("tools") or block.get("parent_features") or []
    tools = []
    for t in raw_tools:
        if not (isinstance(t, str) and t.strip()):
            continue
        ts = t.strip()
        if ts in _DATUMS:
            mapped = _DATUMS[ts]
        elif ts in feature_name_to_id:
            mapped = feature_name_to_id[ts]
        elif ensure_curve_or_sketch_id is not None:
            sid = ensure_curve_or_sketch_id(ts)
            mapped = sid if sid else ts
        else:
            mapped = ts
        if mapped not in tools:
            tools.append(mapped)
    if not tools:
        raise ThinIrMappingError("RESOLVER_GAP", f"{name}: split_body requires >= 1 cutting tool/plane reference")
    node: dict = {"type": "split_body", "tools": tools}
    if block.get("consume_cut_bodies") is True:
        node["consume_cut_bodies"] = True
    return node


def _combine_node(feature: dict, block: dict, feature_name_to_id: dict[str, str]) -> dict:
    """v0.26.8: Map CombineBodies -> IR combine node (add/subtract/common)."""
    name = feature.get("name", "Combine")
    ctype = str(block.get("combine_type") or "add").strip().lower()
    if ctype not in ("add", "subtract", "common"):
        ctype = "add"
    pfs = [p.strip() for p in (block.get("parent_features") or []) if isinstance(p, str) and p.strip()]
    mapped = []
    for pn in pfs:
        nid = feature_name_to_id.get(_strip_body_idx(pn)) or feature_name_to_id.get(pn)
        if nid and nid not in mapped:
            mapped.append(nid)
    if len(mapped) < 2:
        raise ThinIrMappingError(
            "RESOLVER_GAP",
            f"{name}: combine({ctype}) requires >= 2 earlier body-producing nodes (mapped={mapped}, parents={pfs})")
    return {
        "type": "combine",
        "combine_type": ctype,
        "main_body": mapped[0],
        "tool_bodies": mapped[1:],
    }


def _strip_body_idx(name: str) -> str:
    """Strip SolidWorks body occurrence suffix like 'Body-Move/Copy3[2]' -> 'Body-Move/Copy3'."""
    s = str(name or "").strip()
    if s.endswith("]") and "[" in s:
        base, idx = s.rsplit("[", 1)
        if idx[:-1].isdigit():
            return base
    return s


def _find_dead_imported_surface_features(source_features: list) -> set[str]:
    """Identify reference-only imported surfaces (RefSurface) and their MoveCopyBody chain that are
    explicitly deleted by a downstream DeleteBody (keep_bodies=False) and never referenced by any
    live geometric/trim/boolean feature. Fail-closed: if any live feature references them, keep them."""
    feats = [f for f in (source_features or []) if isinstance(f, dict)]
    deleted_names: set[str] = set()
    for f in feats:
        if f.get("type") == "DeleteBody" and isinstance(f.get("delete_body"), dict):
            db = f["delete_body"]
            if db.get("keep_bodies") is False:
                for key in ("parent_features", "bodies"):
                    for nm in (db.get(key) or []):
                        if isinstance(nm, str) and nm:
                            deleted_names.add(_strip_body_idx(nm))

    dead_set: set[str] = {
        str(f["name"]) for f in feats
        if f.get("type") == "RefSurface"
        and isinstance(f.get("name"), str)
        and f["name"] in deleted_names
    }
    if not dead_set:
        return set()

    changed = True
    while changed:
        changed = False
        for f in feats:
            fname = f.get("name")
            if not isinstance(fname, str) or fname in dead_set or f.get("type") != "MoveCopyBody":
                continue
            mcb = f.get("move_copy_body")
            if not isinstance(mcb, dict):
                continue
            bodies = [b for b in (mcb.get("bodies") or []) if isinstance(b, str) and b.strip()]
            if bodies and all(_strip_body_idx(b) in dead_set for b in bodies):
                dead_set.add(fname)
                changed = True

    referenced_by_live: set[str] = set()
    for f in feats:
        fname = f.get("name")
        if fname in dead_set or f.get("type") == "DeleteBody":
            continue
        for v in f.values():
            if isinstance(v, dict):
                for rk in ("parent_features", "parent_curves", "trim_tools", "bodies", "guide_curves"):
                    for item in (v.get(rk) or []):
                        if isinstance(item, str) and _strip_body_idx(item) in dead_set:
                            referenced_by_live.add(_strip_body_idx(item))
                for sk in ("parent_surface", "surface_body", "profile_sketch", "path_sketch"):
                    val = v.get(sk)
                    if isinstance(val, str) and _strip_body_idx(val) in dead_set:
                        referenced_by_live.add(_strip_body_idx(val))

    if referenced_by_live:
        return set()
    return dead_set


def build_partial_ir_skeleton(source_features: list) -> dict:
    """v0.24.0: Non-aborting full-tree IR skeleton & gap audit for mega A-class models (e.g. 1,000+ features).

    Walks every non-system feature in order: records deterministically mapped IR nodes alongside
    structured gap entries for any unmapped/imported features so complex models never die silently
    at feature #1 with 0 mapped nodes. Does NOT mark the result as verified.
    """
    dead_ref_names = _find_dead_imported_surface_features(source_features)
    mapped_nodes: list[dict] = []
    gaps: list[dict] = []
    gaps_by_type: dict[str, int] = {}
    feature_name_to_id: dict[str, str] = {}
    sketches_by_name: dict[str, dict] = {}
    skipped_system = 0
    skipped_suppressed = 0
    skipped_dead_reference: list[str] = []

    for feat in (source_features or []):
        if not isinstance(feat, dict):
            continue
        fname = feat.get("name") or "<unnamed>"
        ftype = feat.get("type") or "<missing>"
        if _is_ignored_feature_type(ftype):
            skipped_system += 1
            continue
        if fname in dead_ref_names:
            skipped_dead_reference.append(f"{fname} ({ftype})")
            continue
        if feat.get("suppressed") is True:
            skipped_suppressed += 1
            continue
        if ftype in ("ProfileFeature", "BeltProfileFeature", "3DProfileFeature"):
            sketches_by_name[fname] = feat
            continue

        matched_block = None
        for blk in _MAPPABLE_BLOCKS:
            if isinstance(feat.get(blk), dict):
                matched_block = blk
                break
        if matched_block is None:
            # v0.25.0: Handle PS5 native types whose C# readback is top-level or freshly added
            _TYPE_FALLBACK = {
                "PlanarSurface": ("surface_planar", feat.get("planar_surface") or {}),
                "UnTrimRefSurf": ("untrim_surface", feat.get("untrim_surface") or {}),
                "Draft": ("draft", feat.get("draft") or {}),
                "CosmeticThread": ("cosmetic_thread", feat.get("cosmetic_thread") or {}),
                "Split": ("split_body", feat.get("split_body") or {}),
                "MoveCopyBody": ("move_copy_body", feat.get("move_copy_body") or {}),
            }
            if ftype in _TYPE_FALLBACK:
                cat, params_blk = _TYPE_FALLBACK[ftype]
                nid = f"n{len(mapped_nodes) + 1}"
                mapped_nodes.append({
                    "id": nid,
                    "source_feature": fname,
                    "source_type": ftype,
                    "ir_category": cat,
                    "params": params_blk,
                })
                feature_name_to_id[fname] = nid
                continue
            if ftype == "CirPattern" and isinstance(feat.get("instances"), int):
                nid = f"n{len(mapped_nodes) + 1}"
                mapped_nodes.append({
                    "id": nid,
                    "source_feature": fname,
                    "source_type": ftype,
                    "ir_category": "circular_pattern",
                    "params": {
                        k: feat[k] for k in ("instances", "equal_spacing", "spacing_deg", "total_angle_deg", "distinct_instances", "wraps")
                        if k in feat
                    },
                })
                feature_name_to_id[fname] = nid
                continue
        if matched_block is not None:
            nid = f"n{len(mapped_nodes) + 1}"
            ir_cat = (
                "surface_sweep" if (matched_block == "sweep" and feat[matched_block].get("is_surface"))
                else ("surface_planar" if matched_block == "planar_surface" else matched_block)
            )
            rec: dict = {
                "id": nid,
                "source_feature": fname,
                "source_type": ftype,
                "ir_category": ir_cat,
                "params": feat[matched_block],
            }
            if feat.get("parent_sketch"):
                rec["parent_sketch"] = feat["parent_sketch"]
            mapped_nodes.append(rec)
            feature_name_to_id[fname] = nid
        else:
            gaps_by_type[ftype] = gaps_by_type.get(ftype, 0) + 1
            gaps.append({
                "source_feature": fname,
                "source_type": ftype,
                "reason": "IMPORTED_NON_PARAMETRIC" if (ftype == "RefSurface" or ftype in _IMPORTED_BODY_TYPES) else "VOCABULARY_GAP",
                "available_keys": [k for k in feat.keys() if k not in ("name", "type", "suppressed", "dimensions", "in_folder")],
            })

    total_geom = len(mapped_nodes) + len(gaps)
    cov_pct = round((len(mapped_nodes) / total_geom * 100.0), 2) if total_geom > 0 else 0.0
    return {
        "schema_version": IR_SCHEMA_VERSION,
        "status": "PARTIAL_SKELETON" if gaps else "FULL_COVERAGE",
        "total_features": len(source_features or []),
        "skipped_system": skipped_system,
        "skipped_suppressed": skipped_suppressed,
        "skipped_dead_reference_features": skipped_dead_reference,
        "sketch_count": len(sketches_by_name),
        "geometric_features_total": total_geom,
        "mapped_count": len(mapped_nodes),
        "gap_count": len(gaps),
        "coverage_pct": cov_pct,
        "gaps_by_type": gaps_by_type,
        "nodes": mapped_nodes,
        "gaps": gaps,
    }
