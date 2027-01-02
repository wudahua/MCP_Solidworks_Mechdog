"""Compiler orchestrator: validate -> (per node) resolve -> lower -> execute, threading
state_version through the run.

Failure model (CAD ops are NOT transactional): nodes run in declaration order; on the first
failure the run STOPS, no rollback is attempted, and the result reports how far it got plus a
feature-level error. The caller (the adapter tool) resyncs state_version afterwards either way.

Public API (consumed by pycompiler/__init__.py and the adapter):
    compile_and_run(port, graph) -> CompileResult
"""
import hashlib
import json
import os
import re
import math
import tempfile
import time

from . import lowering
from .errors import FeatureError
from .ir_schema import (
    analyze_helical_sweep_near_tangent,
    apply_ir_patch,
    check_sketch_geometry_warnings,
    is_crosscad_ir_schema,
    normalize_crosscad_ir,
    snap_helical_sweep_profile,
    validate,
)
from .resolver import (resolve_center_on_face, resolve_component_entity_by_anchor,
                       resolve_edges_by_anchor, resolve_face_by_anchor, resolve_face_on_plane,
                       resolve_top_face)


class CompileResult(object):
    """Outcome of one compile+run. Plain data so the adapter can render it however it likes."""

    def __init__(self):
        self.status = "COMPLETED"          # COMPLETED | FAILED
        self.nodes_total = 0
        self.nodes_completed = 0
        self.exec_calls = 0                # state-bumping ops actually executed
        self.node_log = []                 # [{id, type, status, elapsed_s, ops:[{tool, note, state_version}]}]
        self.final_state_version = None
        self.active_document = None        # last observed SolidWorks activeDocument title
        self.elapsed_s = 0.0
        self.warnings = []
        self.applied_patches = []
        self.bypassed_sketch_constraints = []
        self.design_intent_metrics = None
        self.checkpoint_path = None
        self.resume_from_node = None
        self.error = None                  # {code, message, [node_id, node_type, step]}

    def to_dict(self):
        out = {
            "status": self.status,
            "nodes_total": self.nodes_total,
            "nodes_completed": self.nodes_completed,
            "exec_calls": self.exec_calls,
            "final_state_version": self.final_state_version,
            "active_document": self.active_document,
            "elapsed_s": self.elapsed_s,
            "warnings": self.warnings,
            "warning_count": len(self.warnings),
            "warnings_truncated": False,
            "error": self.error,
            "node_log": self.node_log,
        }
        if self.applied_patches:
            out["applied_patches"] = self.applied_patches
        if self.bypassed_sketch_constraints:
            out["bypassed_sketch_constraints"] = self.bypassed_sketch_constraints
        if self.design_intent_metrics:
            out["design_intent_metrics"] = self.design_intent_metrics
        return out

    def summary(self):
        """One-line human-readable summary for the MCP result string."""
        doc_part = (" | document=%s" % self.active_document) if self.active_document else ""
        patch_part = (" | patches=%d" % len(self.applied_patches)) if self.applied_patches else ""
        if self.warnings:
            adv_prefixes = (
                "OVERLAPPING_CONTOURS_EVEN_ODD_ADVISORY",
                "SINGLE_SIDED_THROUGH_ALL_MULTI_CONTOUR_ADVISORY",
            )
            adv_counts: dict[str, int] = {}
            other_warnings: list[str] = []
            seen_other: set[str] = set()
            for w in self.warnings:
                ws = str(w)
                matched_prefix = None
                for pfx in adv_prefixes:
                    if ws.startswith(pfx):
                        matched_prefix = pfx
                        break
                if matched_prefix is not None:
                    adv_counts[matched_prefix] = adv_counts.get(matched_prefix, 0) + 1
                elif ws not in seen_other:
                    seen_other.add(ws)
                    other_warnings.append(ws)
            parts = list(other_warnings[:3])
            for pfx, cnt in adv_counts.items():
                parts.append("%s(count=%d, handled=true)" % (pfx, cnt))
            total_shown = len(other_warnings[:3]) + len(adv_counts)
            shown = "; ".join(parts)
            extra_other = len(other_warnings) - 3
            if extra_other > 0:
                shown += "; +%d more" % extra_other
            warn_part = " | warnings=%d (%s)" % (len(self.warnings), shown)
        else:
            warn_part = ""
        if self.status == "COMPLETED":
            intent_part = ""
            if isinstance(self.design_intent_metrics, dict) and self.design_intent_metrics.get("sketches_with_intent", 0) > 0:
                dim_m = self.design_intent_metrics
                intent_part = (
                    " | intent=c:%d/%d,d:%d/%d,fd:%d/%d"
                    % (
                        dim_m.get("constraints_retained", 0),
                        dim_m.get("constraints_attempted", 0),
                        dim_m.get("dimensions_retained", 0),
                        dim_m.get("dimensions_attempted", 0),
                        dim_m.get("fully_defined_sketches", 0),
                        dim_m.get("sketches_with_intent", 0),
                    )
                )
            return ("COMPLETED | IR built %d/%d nodes | exec_calls=%d%s%s%s | elapsed=%.2fs%s"
                    % (self.nodes_completed, self.nodes_total, self.exec_calls, doc_part, patch_part, intent_part, self.elapsed_s, warn_part))
        err = self.error or {}
        if err.get("code") == "VALIDATION_FAILED":
            return "FAILED | VALIDATION_FAILED | %s | no execution performed" % err.get("message")
        node = err.get("node_id")
        step = err.get("step")
        last_done = ""
        for rec in reversed(self.node_log):
            if rec.get("status") == "COMPLETED":
                last_feat = rec.get("feature_name") or ""
                last_done = " | last_completed=%s%s" % (
                    rec.get("id"), (" (%s)" % last_feat) if last_feat else "")
                break
        if not last_done and err.get("last_completed_id"):
            lf = err.get("last_completed_feature") or ""
            last_done = " | last_completed=%s%s" % (
                err.get("last_completed_id"), (" (%s)" % lf) if lf else "")
        unacc_part = ""
        if err.get("suspected_unaccounted_features"):
            unacc_part = " | suspected_unaccounted=%s" % err.get("suspected_unaccounted_features")
        ckpt_part = ""
        if self.checkpoint_path:
            ckpt_part = " | checkpoint=%s" % self.checkpoint_path
            if self.resume_from_node:
                ckpt_part += " | resume_from_node=%s (re-run with resume=True and checkpoint_path=%s)" % (
                    self.resume_from_node, self.checkpoint_path)
        return ("FAILED | %s | node %s (%s)%s: %s | completed %d/%d nodes before failure%s%s%s%s "
                "(partial geometry may remain — CAD ops are not transactional)"
                % (err.get("code"), node, err.get("node_type"),
                   (" step=%s" % step) if step else "", err.get("message"),
                   self.nodes_completed, self.nodes_total, patch_part, last_done, unacc_part, ckpt_part))


_MAX_SUBASSEMBLY_DEPTH = 8


def _build_subassembly(port, node, sv, subassembly_cache, depth, require_sketch_frame, rec):
    """Bottom-up recursive subassembly builder (v0.5.1 Track B2).
    Builds a component's subassembly_graph or subassembly_artifact into a saved .SLDASM
    (deduplicated within one compile run by content hash), closes the subassembly window,
    reactivates the parent assembly, and returns (saved_path, refreshed_sv, extra_exec_calls)."""
    nid = node.get("id") or "subasm"
    if depth >= _MAX_SUBASSEMBLY_DEPTH:
        raise FeatureError(
            "nested subassembly exceeded max recursion depth (%d)" % _MAX_SUBASSEMBLY_DEPTH,
            code="SUBASSEMBLY_MAX_DEPTH", node_id=nid, step="build_subassembly",
        )
    sub_graph = node.get("subassembly_graph")
    if sub_graph is None:
        art_path = os.path.abspath(str(node.get("subassembly_artifact") or ""))
        if not os.path.isfile(art_path):
            raise FeatureError(
                "subassembly_artifact not found: %s" % art_path,
                code="SUBASSEMBLY_ARTIFACT_NOT_FOUND", node_id=nid, step="build_subassembly",
            )
        try:
            with open(art_path, "r", encoding="utf-8-sig") as fh:
                art_obj = json.load(fh)
        except Exception as ex:
            raise FeatureError(
                "failed to read subassembly_artifact '%s': %s" % (art_path, ex),
                code="SUBASSEMBLY_ARTIFACT_INVALID", node_id=nid, step="build_subassembly",
            )
        sub_graph = (art_obj.get("ir") or {}).get("graph") if isinstance(art_obj, dict) else None
        if not isinstance(sub_graph, dict):
            raise FeatureError(
                "subassembly_artifact '%s' has no ir.graph" % art_path,
                code="SUBASSEMBLY_IR_MISSING", node_id=nid, step="build_subassembly",
            )

    canonical = json.dumps(sub_graph, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    cache_key = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    explicit_save = node.get("save_as")
    if explicit_save:
        cache_key = cache_key + "|" + os.path.abspath(explicit_save)

    if cache_key in subassembly_cache:
        cached_path = subassembly_cache[cache_key]
        if rec is not None:
            rec["subassembly_reused"] = cached_path
            cf_cached = subassembly_cache.get("__child_features__:" + cache_key)
            if isinstance(cf_cached, dict):
                rec["_child_features"] = dict(cf_cached)
        return cached_path, sv, 0

    exec_calls = 0
    vs = port.execute("verify_state", {}, sv)
    exec_calls += 1
    parent_doc = (vs.get("cadState") or {}).get("activeDocument")

    opened = port.execute("open_new_assembly", {"close_previous": False}, sv)
    exec_calls += 1
    sv = _advance(opened, sv, nid, "component", lowering.Op("open_new_assembly", {}, "open child subassembly"))
    child_doc = (opened.get("cadState") or {}).get("activeDocument")

    sub_res = compile_and_run(
        port, sub_graph,
        require_sketch_frame=require_sketch_frame,
        _subassembly_cache=subassembly_cache,
        _depth=depth + 1,
    )
    exec_calls += sub_res.exec_calls
    if sub_res.status != "COMPLETED":
        err = sub_res.error or {}
        raise FeatureError(
            "nested subassembly '%s' build failed: %s: %s" % (nid, err.get("code"), err.get("message")),
            code="SUBASSEMBLY_BUILD_FAILED", node_id=nid, step="build_subassembly",
        )
    sv = port.get_state()

    if explicit_save:
        save_path = os.path.abspath(explicit_save)
    else:
        sub_dir = os.path.join(tempfile.gettempdir(), "mechdog_subassemblies")
        os.makedirs(sub_dir, exist_ok=True)
        safe_id = re.sub(r"[^A-Za-z0-9._-]+", "_", str(nid))[:40] or "subasm"
        save_path = os.path.join(sub_dir, "%s_%s.SLDASM" % (safe_id, cache_key[:10]))
    saved = port.execute("save_document", {"file_path": save_path}, sv)
    exec_calls += 1
    sv = _advance(saved, sv, nid, "component", lowering.Op("save_document", {"file_path": save_path}, "save child subassembly"))
    saved_doc = (saved.get("cadState") or {}).get("activeDocument") or child_doc

    if saved_doc and saved_doc != parent_doc:
        closed = port.execute("close_document", {"title": saved_doc}, sv)
        exec_calls += 1
        if closed.get("status") == "COMPLETED":
            sv = _advance(closed, sv, nid, "component", lowering.Op("close_document", {"title": saved_doc}, "close child subassembly"))
    if parent_doc:
        act = port.execute("activate_document", {"title": parent_doc}, sv)
        exec_calls += 1
        sv = _advance(act, sv, nid, "component", lowering.Op("activate_document", {"title": parent_doc}, "reactivate parent assembly"))
    sv = port.get_state()

    subassembly_cache[cache_key] = save_path
    child_feat_map = {
        str(nr.get("id")): str(nr.get("feature_name"))
        for nr in (sub_res.node_log or [])
        if isinstance(nr, dict) and nr.get("id") and nr.get("feature_name")
    }
    subassembly_cache["__child_features__:" + cache_key] = child_feat_map
    if rec is not None:
        rec["subassembly_built"] = save_path
        rec["_child_features"] = dict(child_feat_map)
    return save_path, sv, exec_calls


def _build_ir_component(port, node, ir_path, sv, subassembly_cache, depth, require_sketch_frame, rec):
    """v0.20.1 (Direction B): Package-aware compiler for crosscad-package/1 component references.
    When a component's source.path points to a .ir.json/.json IR file, builds it into a
    content-hash-cached .SLDPRT (part IR) or .SLDASM (nested assembly IR), closes the child
    document, reactivates the parent assembly, and returns (saved_path, refreshed_sv, extra_exec_calls)."""
    nid = node.get("id") or "comp_ir"
    abs_ir = os.path.abspath(str(ir_path))
    if not os.path.isfile(abs_ir):
        raise FeatureError(
            "component IR file not found: %s" % abs_ir,
            code="COMPONENT_IR_NOT_FOUND", node_id=nid, step="build_ir_component",
        )
    try:
        with open(abs_ir, "r", encoding="utf-8-sig") as fh:
            comp_graph = json.load(fh)
    except Exception as ex:
        raise FeatureError(
            "failed to parse component IR '%s': %s" % (abs_ir, ex),
            code="COMPONENT_IR_INVALID", node_id=nid, step="build_ir_component",
        )
    if not isinstance(comp_graph, dict) or not isinstance(comp_graph.get("nodes"), list):
        raise FeatureError(
            "component IR '%s' is not a valid Feature Graph object" % abs_ir,
            code="COMPONENT_IR_INVALID", node_id=nid, step="build_ir_component",
        )

    # Detect whether this IR is a nested assembly or a leaf part
    is_asm = (
        comp_graph.get("kind") == "assembly"
        or comp_graph.get("document_type") == "assembly"
        or any(isinstance(n, dict) and n.get("type") in ("component", "mate", "belt_chain") for n in comp_graph["nodes"])
    )
    if is_asm:
        # Resolve relative paths inside nested package assembly IR against package root (or its own dir)
        gdir = os.path.dirname(abs_ir)
        parent_dir = os.path.dirname(gdir)
        pkg_root = parent_dir if (os.path.basename(gdir).lower() == "assemblies" and os.path.isfile(os.path.join(parent_dir, "manifest.json"))) else gdir
        resolved_nodes = []
        for cn in comp_graph["nodes"]:
            if isinstance(cn, dict) and cn.get("type") == "component" and isinstance(cn.get("source"), dict):
                cn2 = dict(cn)
                src2 = dict(cn["source"])
                sp = str(src2.get("path") or "").strip()
                if sp and not os.path.isabs(sp):
                    src2["path"] = os.path.normpath(os.path.join(pkg_root, sp))
                    cn2["source"] = src2
                resolved_nodes.append(cn2)
            else:
                resolved_nodes.append(cn)
        sub_node = dict(node, subassembly_graph=dict(comp_graph, nodes=resolved_nodes))
        return _build_subassembly(port, sub_node, sv, subassembly_cache, depth, require_sketch_frame, rec)

    canonical = json.dumps(comp_graph, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    cache_key = "part:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    if cache_key in subassembly_cache:
        cached_path = subassembly_cache[cache_key]
        if rec is not None:
            rec["ir_part_reused"] = cached_path
        return cached_path, sv, 0

    exec_calls = 0
    vs = port.execute("verify_state", {}, sv)
    exec_calls += 1
    parent_doc = (vs.get("cadState") or {}).get("activeDocument")

    opened = port.execute("open_new_part", {"close_previous": False}, sv)
    exec_calls += 1
    sv = _advance(opened, sv, nid, "component", lowering.Op("open_new_part", {}, "open leaf part for package IR"))
    child_doc = (opened.get("cadState") or {}).get("activeDocument")

    part_res = compile_and_run(
        port, comp_graph,
        require_sketch_frame=require_sketch_frame,
        _subassembly_cache=subassembly_cache,
        _depth=depth + 1,
    )
    exec_calls += part_res.exec_calls
    if part_res.status != "COMPLETED":
        err = part_res.error or {}
        raise FeatureError(
            "package part IR '%s' build failed: %s: %s" % (os.path.basename(abs_ir), err.get("code"), err.get("message")),
            code="COMPONENT_IR_BUILD_FAILED", node_id=nid, step="build_ir_component",
        )
    sv = port.get_state()

    part_dir = os.path.join(tempfile.gettempdir(), "mechdog_pkg_parts")
    os.makedirs(part_dir, exist_ok=True)
    stem = re.sub(r"\.ir$", "", os.path.splitext(os.path.basename(abs_ir))[0], flags=re.IGNORECASE)
    safe_stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem)[:40] or "part"
    save_path = os.path.join(part_dir, "%s_%s.SLDPRT" % (safe_stem, cache_key.split(":", 1)[1][:10]))

    saved = port.execute("save_document", {"file_path": save_path}, sv)
    exec_calls += 1
    sv = _advance(saved, sv, nid, "component", lowering.Op("save_document", {"file_path": save_path}, "save built package part"))
    saved_doc = (saved.get("cadState") or {}).get("activeDocument") or child_doc

    if saved_doc and saved_doc != parent_doc:
        closed = port.execute("close_document", {"title": saved_doc}, sv)
        exec_calls += 1
        if closed.get("status") == "COMPLETED":
            sv = _advance(closed, sv, nid, "component", lowering.Op("close_document", {"title": saved_doc}, "close built package part"))
    if parent_doc:
        act = port.execute("activate_document", {"title": parent_doc}, sv)
        exec_calls += 1
        sv = _advance(act, sv, nid, "component", lowering.Op("activate_document", {"title": parent_doc}, "reactivate parent assembly"))
    sv = port.get_state()

    subassembly_cache[cache_key] = save_path
    if rec is not None:
        rec["ir_part_built"] = save_path
    return save_path, sv, exec_calls


def _save_checkpoint(ckpt_path, payload):
    """Atomically persist node-level compile checkpoint to disk (v0.5.2 Track B3)."""
    full = os.path.abspath(ckpt_path)
    parent = os.path.dirname(full)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = full + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, full)


def _is_edge_descending_lex(start, end, tol=1e-9):
    """CrossCAD-IR v1.2 §2.2.1: Return True iff non-closed edge runs descending in world (x, y, z)."""
    if not (isinstance(start, list) and len(start) >= 3 and isinstance(end, list) and len(end) >= 3):
        return False
    for axis in (0, 1, 2):
        diff = float(start[axis]) - float(end[axis])
        if abs(diff) > tol:
            return diff > 0.0
    return False


def _sort_var_fillet_control_points_by_edge(control_points, start, end):
    """Sort var_fillet control_points with 3D `point` anchors along edge direction start -> end.

    Returns (sorted_points, did_sort_by_point). Only activates when every control point is a dict
    carrying a 3-number `point` list (and no `ratio`) and `start`/`end` form a non-degenerate edge.
    """
    if not (isinstance(control_points, list) and control_points):
        return control_points, False
    if not (isinstance(start, (list, tuple)) and len(start) >= 3 and isinstance(end, (list, tuple)) and len(end) >= 3):
        return control_points, False
    for cp in control_points:
        if not isinstance(cp, dict) or cp.get("ratio") is not None:
            return control_points, False
        pt = cp.get("point")
        if not (isinstance(pt, (list, tuple)) and len(pt) >= 3):
            return control_points, False
        try:
            _ = (float(pt[0]), float(pt[1]), float(pt[2]))
        except (TypeError, ValueError):
            return control_points, False
    sx, sy, sz = float(start[0]), float(start[1]), float(start[2])
    vx, vy, vz = float(end[0]) - sx, float(end[1]) - sy, float(end[2]) - sz
    vlen2 = vx * vx + vy * vy + vz * vz
    if vlen2 <= 1e-18:
        return control_points, False

    def _proj(cp):
        pt = cp["point"]
        return ((float(pt[0]) - sx) * vx + (float(pt[1]) - sy) * vy + (float(pt[2]) - sz) * vz) / vlen2

    return sorted(control_points, key=_proj), True


def _unit_normal_from_frame(frame):
    """Return unit normal [nx, ny, nz] = normalize(xdir x ydir) from a sketch frame dict, or None."""
    if not isinstance(frame, dict):
        return None
    xd = frame.get("xdir")
    yd = frame.get("ydir")
    if not (isinstance(xd, list) and len(xd) >= 3 and isinstance(yd, list) and len(yd) >= 3):
        return None
    nx = float(xd[1]) * float(yd[2]) - float(xd[2]) * float(yd[1])
    ny = float(xd[2]) * float(yd[0]) - float(xd[0]) * float(yd[2])
    nz = float(xd[0]) * float(yd[1]) - float(xd[1]) * float(yd[0])
    mag = math.sqrt(nx * nx + ny * ny + nz * nz)
    if mag < 1e-12:
        return None
    return [nx / mag, ny / mag, nz / mag]


def _resolve_extrude_direction_basis(graph):
    """SW-03: Determine effective extrude_direction_basis and optional advisory warning."""
    edb = graph.get("extrude_direction_basis")
    if edb in ("sketch_frame", "canonical_datum"):
        return edb, None
    sv = str(graph.get("schema_version") or "")
    src = str(graph.get("source_cad") or "").strip().lower()
    if sv.startswith("crosscad-ir/") and src in ("creo", "catia"):
        return "sketch_frame", "graph: EXTRUDE_DIRECTION_BASIS_INFERRED: sketch_frame"
    return "canonical_datum", None


def _bubble_node_warnings(result, nid, rec):
    """SW-03: Bubble per-node rec['warnings'] up to result.warnings (deduplicated)."""
    for w in rec.get("warnings") or []:
        w_str = str(w)
        if nid and not (
            w_str.startswith(f"node {nid}:")
            or w_str.startswith(f"{nid}:")
            or w_str.startswith("graph:")
        ):
            w_str = f"{nid}: {w_str}"
        if w_str not in result.warnings:
            result.warnings.append(w_str)


def _build_doc_key_component(port, node, doc_key, doc_registry, sv, subassembly_cache, doc_key_map, visiting_doc_keys, depth, require_sketch_frame, rec):
    """Resolve and build a component referencing `source.doc_key` from an envelope document registry.

    Validates topology (no cycles, max depth) and optional source.hash, caches built .SLDPRT/.SLDASM
    in a realpath-normalized temp directory, and binds `doc_key -> native_path` in `doc_key_map`
    without ever mutating or writing back to source files.
    """
    nid = node.get("id") or "comp_dockey"
    if depth >= _MAX_SUBASSEMBLY_DEPTH:
        raise FeatureError(
            "nested doc_key component exceeded max recursion depth (%d)" % _MAX_SUBASSEMBLY_DEPTH,
            code="SUBASSEMBLY_MAX_DEPTH", node_id=nid, step="build_doc_key_component",
        )
    if doc_key in visiting_doc_keys:
        raise FeatureError(
            "cyclic doc_key reference detected for '%s'" % doc_key,
            code="DOC_KEY_CYCLE", node_id=nid, step="build_doc_key_component",
        )
    if not isinstance(doc_registry, dict) or doc_key not in doc_registry:
        raise FeatureError(
            "component source.doc_key '%s' not found in document registry" % doc_key,
            code="DOC_KEY_UNRESOLVED", node_id=nid, step="build_doc_key_component",
        )
    comp_graph = doc_registry[doc_key]
    if not isinstance(comp_graph, dict) or not isinstance(comp_graph.get("nodes"), list):
        raise FeatureError(
            "document registry entry for doc_key '%s' is not a valid Feature Graph" % doc_key,
            code="COMPONENT_IR_INVALID", node_id=nid, step="build_doc_key_component",
        )
    canonical = json.dumps(comp_graph, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    expected_hash = (node.get("source") or {}).get("hash")
    if isinstance(expected_hash, str) and expected_hash.strip():
        exp_clean = expected_hash.strip()
        if exp_clean.lower().startswith("sha256:"):
            exp_clean = exp_clean.split(":", 1)[1]
        if exp_clean.lower() != digest.lower():
            raise FeatureError(
                "doc_key '%s' hash mismatch (expected %s, got %s)" % (doc_key, exp_clean, digest),
                code="DOC_KEY_HASH_MISMATCH", node_id=nid, step="build_doc_key_component",
            )

    if doc_key in doc_key_map:
        cached_path = doc_key_map[doc_key]
        if rec is not None:
            rec["doc_key_reused"] = cached_path
            cf_cached = subassembly_cache.get("__dockey_child_features__:" + str(doc_key))
            if isinstance(cf_cached, dict):
                rec["_child_features"] = dict(cf_cached)
        return cached_path, sv, 0

    is_asm = (
        comp_graph.get("kind") == "assembly"
        or comp_graph.get("document_type") == "assembly"
        or any(isinstance(n, dict) and n.get("type") in ("component", "component_pattern", "mate", "belt_chain") for n in comp_graph["nodes"])
    )
    cache_key = ("dockey_asm:" if is_asm else "dockey_part:") + digest
    if cache_key in subassembly_cache:
        cached_path = subassembly_cache[cache_key]
        doc_key_map[doc_key] = cached_path
        if rec is not None:
            rec["doc_key_reused"] = cached_path
            cf_cached = subassembly_cache.get("__child_features__:" + cache_key)
            if isinstance(cf_cached, dict):
                rec["_child_features"] = dict(cf_cached)
        return cached_path, sv, 0

    exec_calls = 0
    vs = port.execute("verify_state", {}, sv)
    exec_calls += 1
    parent_doc = (vs.get("cadState") or {}).get("activeDocument")

    open_tool = "open_new_assembly" if is_asm else "open_new_part"
    opened = port.execute(open_tool, {"close_previous": False}, sv)
    exec_calls += 1
    sv = _advance(opened, sv, nid, "component", lowering.Op(open_tool, {}, "open doc_key child document"))
    child_doc = (opened.get("cadState") or {}).get("activeDocument")

    child_res = compile_and_run(
        port, comp_graph,
        require_sketch_frame=require_sketch_frame,
        doc_registry=doc_registry,
        _subassembly_cache=subassembly_cache,
        _doc_key_map=doc_key_map,
        _visiting_doc_keys=visiting_doc_keys | {doc_key},
        _depth=depth + 1,
    )
    exec_calls += child_res.exec_calls
    if child_res.status != "COMPLETED":
        err = child_res.error or {}
        raise FeatureError(
            "doc_key component '%s' build failed: %s: %s" % (doc_key, err.get("code"), err.get("message")),
            code="COMPONENT_IR_BUILD_FAILED", node_id=nid, step="build_doc_key_component",
        )
    sv = port.get_state()

    tmp_base = os.path.realpath(tempfile.gettempdir())
    if tmp_base.startswith("\\\\?\\"):
        tmp_base = tmp_base[4:]
    cache_dir = os.path.join(tmp_base, "mechdog_doc_key_cache")
    os.makedirs(cache_dir, exist_ok=True)
    safe_key = re.sub(r"[^A-Za-z0-9._-]+", "_", str(doc_key))[:40] or "doc"
    ext = ".SLDASM" if is_asm else ".SLDPRT"
    save_path = os.path.join(cache_dir, "%s_%s%s" % (safe_key, digest[:10], ext))

    saved = port.execute("save_document", {"file_path": save_path}, sv)
    exec_calls += 1
    sv = _advance(saved, sv, nid, "component", lowering.Op("save_document", {"file_path": save_path}, "save built doc_key document"))
    saved_doc = (saved.get("cadState") or {}).get("activeDocument") or child_doc

    if saved_doc and saved_doc != parent_doc:
        closed = port.execute("close_document", {"title": saved_doc}, sv)
        exec_calls += 1
        if closed.get("status") == "COMPLETED":
            sv = _advance(closed, sv, nid, "component", lowering.Op("close_document", {"title": saved_doc}, "close built doc_key document"))
    if parent_doc:
        act = port.execute("activate_document", {"title": parent_doc}, sv)
        exec_calls += 1
        sv = _advance(act, sv, nid, "component", lowering.Op("activate_document", {"title": parent_doc}, "reactivate parent assembly"))
    sv = port.get_state()

    subassembly_cache[cache_key] = save_path
    doc_key_map[doc_key] = save_path
    if is_asm:
        child_feat_map = {
            str(nr.get("id")): str(nr.get("feature_name"))
            for nr in (child_res.node_log or [])
            if isinstance(nr, dict) and nr.get("id") and nr.get("feature_name")
        }
        subassembly_cache["__child_features__:" + cache_key] = child_feat_map
        subassembly_cache["__dockey_child_features__:" + str(doc_key)] = child_feat_map
        if rec is not None:
            rec["_child_features"] = dict(child_feat_map)
    if rec is not None:
        rec["doc_key_built"] = save_path
    return save_path, sv, exec_calls


def _norm_doc_title(name):
    if not name:
        return ""
    s = os.path.basename(str(name).replace("\\", "/")).strip()
    low = s.lower()
    for ext in (".sldprt", ".sldasm", ".slddrw"):
        if low.endswith(ext):
            s = s[:-len(ext)]
            break
    return s.casefold()


def _feature_type_matches_node(node_type, feat_type):
    ft = str(feat_type or "").strip().lower()
    nt = str(node_type or "").strip().lower()
    if not ft or not nt:
        return False
    mapping = {
        "fillet": ("fillet", "varfillet", "roundfillet", "simplefillet", "constantradiusfillet"),
        "chamfer": ("chamfer",),
        "extrude": ("extrusion", "ice", "boss", "cut", "thin"),
        "revolve": ("revolution", "revcut", "revolve"),
        "hole": ("holewzd", "hole", "ice", "extrusion"),
        "shell": ("shell",),
        "mirror": ("mirrorpattern", "mirrorstock", "mirror"),
        "linear_pattern": ("lpattern", "linearpattern"),
        "circular_pattern": ("cirpattern", "circularpattern"),
        "curve_pattern": ("curvepattern",),
        "sketch": ("profilefeature", "3dprofilefeature", "sketch"),
        "reference_plane": ("refplane",),
        "reference_axis": ("refaxis",),
        "box": ("extrusion", "boss"),
        "loft": ("blend", "loft"),
        "sweep": ("sweep",),
        "rib": ("rib",),
    }
    accepted = mapping.get(nt)
    if not accepted:
        return nt in ft
    return any(tok in ft for tok in accepted)


def _base_feat_name(name):
    s = str(name or "").strip()
    if s.endswith("]"):
        lb = s.rfind("[")
        if lb > 0 and s[lb + 1:-1].isdigit():
            return s[:lb]
    return s


def _compute_trailing_unaccounted(live_features, claimed_names, allow_skip_leading_defaults=False):
    if not live_features:
        return []
    claimed = {str(n) for n in claimed_names if n} | {_base_feat_name(n) for n in claimed_names if n}
    last_claimed_idx = -1
    for i, feat in enumerate(live_features):
        fname = feat.get("name") if isinstance(feat, dict) else None
        if fname and str(fname) in claimed:
            last_claimed_idx = i
    if last_claimed_idx >= 0:
        return [
            f for f in live_features[last_claimed_idx + 1:]
            if isinstance(f, dict) and f.get("name") and str(f["name"]) not in claimed
        ]
    out = []
    for f in live_features:
        if not isinstance(f, dict) or not f.get("name"):
            continue
        ftype = str(f.get("type") or "")
        if allow_skip_leading_defaults and ftype in ("OriginProfileFeature", "RefPlane", "RefAxis", "RefPoint"):
            continue
        allow_skip_leading_defaults = False
        out.append(f)
    return out


def _build_checkpoint_payload(
    *, graph_sha, active_document, server_instance, completed_nodes, nodes_total,
    last_completed_id, node_features, state_version, sketch_frames=None,
    fillet_feature_to_node=None, node_types=None,
    pending_node=None, pending_op_index=None, pending_tool=None,
    operation_id=None, completed_sub_ops=None,
):
    payload = {
        "checkpoint_schema": 2,
        "graph_sha256": graph_sha,
        "document": active_document,
        "active_document": active_document,
        "server_instance": server_instance,
        "completed_nodes": completed_nodes,
        "nodes_total": nodes_total,
        "last_completed_id": last_completed_id,
        "pending_node": pending_node,
        "pending_op_index": pending_op_index,
        "pending_tool": pending_tool,
        "operation_id": operation_id,
        "completed_sub_ops": list(completed_sub_ops or []),
        "state_version": state_version,
        "node_features": dict(node_features or {}),
    }
    if node_types:
        payload["node_types"] = dict(node_types)
    if sketch_frames:
        payload["sketch_frames"] = dict(sketch_frames)
    if fillet_feature_to_node:
        payload["fillet_feature_to_node"] = dict(fillet_feature_to_node)
    return payload


def _load_manifest_key_map(root_dir):
    """Return {stem_or_key_casefold: relative_ir_path} from manifest.json if present."""
    if not root_dir:
        return {}
    manifest_path = os.path.join(root_dir, "manifest.json")
    if not os.path.isfile(manifest_path):
        return {}
    key_map = {}

    def _stem_from_rel(rel_path):
        bn = os.path.basename(str(rel_path).replace("\\", "/"))
        if bn.lower().endswith(".ir.json"):
            return bn[:-8]
        return os.path.splitext(bn)[0]

    try:
        with open(manifest_path, "r", encoding="utf-8-sig") as mfh:
            mobj = json.load(mfh)
        if isinstance(mobj, dict):
            for rec in (mobj.get("parts") or []):
                if not isinstance(rec, dict):
                    continue
                rel = rec.get("path") or rec.get("ir_path")
                if not rel:
                    continue
                rel_s = str(rel)
                pk = rec.get("part_key")
                if pk:
                    key_map[str(pk).strip().casefold()] = rel_s
                else:
                    stem = _stem_from_rel(rel_s).strip()
                    if stem:
                        key_map[stem.casefold()] = rel_s
                sf = rec.get("source_filename")
                if sf:
                    key_map[os.path.splitext(os.path.basename(str(sf)))[0].casefold()] = rel_s
            for rec in (mobj.get("assemblies") or []):
                if not isinstance(rec, dict):
                    continue
                rel = rec.get("path") or rec.get("ir_path")
                if not rel:
                    continue
                rel_s = str(rel)
                ak = rec.get("asm_key")
                if ak:
                    key_map[str(ak).strip().casefold()] = rel_s
                else:
                    stem = _stem_from_rel(rel_s).strip()
                    if stem:
                        key_map[stem.casefold()] = rel_s
    except Exception:
        return {}
    return key_map


def resolve_package_component_paths(graph_obj, base_dir="", graph_file="", pkg_root="", explicit_base=False):
    """Resolve relative component source.path / part_key entries cleanly (non-mutating copy).

    Priority for relative source.path `p`:
      1. `<abs_base>/<p>` if it exists.
      2. `ir_<basename>` or stripped `ir_` sibling in `<abs_base>` if it exists.
      3. `manifest.json` `ir_path` fallback in `pkg_root` / `abs_base` ONLY when base_dir was
         not explicitly pinned to a built-parts directory (or when source explicitly asked for
         a `part_key` / `.json`).
    """
    if not isinstance(graph_obj, dict):
        return graph_obj
    nodes = graph_obj.get("nodes")
    if not isinstance(nodes, list):
        return graph_obj

    resolved_base = base_dir.strip() if base_dir else ""
    detected_pkg_root = pkg_root.strip() if pkg_root else ""
    if graph_file:
        gpath = os.path.abspath(graph_file)
        gdir = os.path.dirname(gpath)
        parent_dir = os.path.dirname(gdir)
        if (
            os.path.basename(gdir).lower() in ("assemblies", "parts")
            and os.path.isfile(os.path.join(parent_dir, "manifest.json"))
            and not detected_pkg_root
        ):
            detected_pkg_root = parent_dir
        if not resolved_base:
            resolved_base = detected_pkg_root or gdir
    if not resolved_base and not detected_pkg_root:
        return graph_obj
    abs_base = os.path.abspath(resolved_base) if resolved_base else os.path.abspath(detected_pkg_root)
    if not detected_pkg_root and os.path.isfile(os.path.join(abs_base, "manifest.json")):
        detected_pkg_root = abs_base

    pkg_key_map = _load_manifest_key_map(detected_pkg_root) if detected_pkg_root else {}
    if not pkg_key_map and abs_base != detected_pkg_root:
        pkg_key_map = _load_manifest_key_map(abs_base)
    manifest_dir = detected_pkg_root if (detected_pkg_root and os.path.isfile(os.path.join(detected_pkg_root, "manifest.json"))) else abs_base

    changed = False
    new_nodes = []
    for n in nodes:
        if isinstance(n, dict) and n.get("type") == "component":
            n2 = dict(n)
            src = n2.get("source")
            if isinstance(src, dict):
                p = str(src.get("path") or "").strip()
                if not p and src.get("part_key") and pkg_key_map:
                    rel_ir = pkg_key_map.get(str(src["part_key"]).strip().casefold())
                    if rel_ir:
                        src2 = dict(src)
                        src2["path"] = os.path.normpath(os.path.join(manifest_dir, rel_ir))
                        n2["source"] = src2
                        changed = True
                elif p and not os.path.isabs(p):
                    cand1 = os.path.normpath(os.path.join(abs_base, p))
                    chosen = cand1
                    if not os.path.isfile(cand1):
                        p_dir = os.path.dirname(cand1)
                        p_base = os.path.basename(cand1)
                        alt_name = p_base[3:] if p_base.lower().startswith("ir_") else ("ir_" + p_base)
                        cand2 = os.path.normpath(os.path.join(p_dir, alt_name))
                        if os.path.isfile(cand2):
                            chosen = cand2
                        elif pkg_key_map and (not explicit_base or p.lower().endswith(".json")):
                            stem = os.path.splitext(p_base)[0].casefold()
                            rel_ir = pkg_key_map.get(stem)
                            if rel_ir:
                                cand3 = os.path.normpath(os.path.join(manifest_dir, rel_ir))
                                if os.path.isfile(cand3):
                                    chosen = cand3
                    src2 = dict(src)
                    src2["path"] = chosen
                    n2["source"] = src2
                    changed = True
            if isinstance(n2.get("subassembly_graph"), dict):
                sub2 = resolve_package_component_paths(
                    n2["subassembly_graph"],
                    base_dir=abs_base,
                    pkg_root=detected_pkg_root,
                    explicit_base=explicit_base,
                )
                if sub2 is not n2["subassembly_graph"]:
                    n2["subassembly_graph"] = sub2
                    changed = True
            new_nodes.append(n2)
        else:
            new_nodes.append(n)
    if not changed:
        return graph_obj
    out = dict(graph_obj)
    out["nodes"] = new_nodes
    return out


_ACTIVE_SKETCH_CONSUMERS = frozenset((
    "extrude", "revolve", "rib", "sweep", "sheet_metal", "sketched_bend",
    "surface_extrude", "surface_revolve", "surface_sweep", "split_line", "projected_curve",
))


def analyze_node_dependencies(graph):
    """Analyze node dependencies and unsplittable active-sketch / reference chains."""
    nodes = [n for n in (graph.get("nodes") or []) if isinstance(n, dict)]
    known_ids = {n.get("id") for n in nodes if n.get("id")}
    id_to_idx = {n["id"]: i for i, n in enumerate(nodes) if n.get("id")}
    deps = {}
    unsplittable_groups = []
    # Build union-find only for active-sketch -> immediately consuming feature edges.
    parent = list(range(len(nodes)))

    def _find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def _union(a, b):
        ra, rb = _find(a), _find(b)
        if ra != rb:
            parent[rb] = ra

    def _collect_refs(node):
        refs = []
        for sk_key in ("sketch", "path", "curve", "seed", "surface", "axis_ref", "plane_ref"):
            v = node.get(sk_key)
            if isinstance(v, str) and v in known_ids:
                refs.append(v)
        for list_key in ("profiles", "guide_curves", "features", "bodies", "tools", "surfaces"):
            lst = node.get(list_key)
            if isinstance(lst, list):
                for item in lst:
                    if isinstance(item, str) and item in known_ids:
                        refs.append(item)
        if node.get("type") == "mate" and isinstance(node.get("sides"), list):
            for s in node["sides"]:
                cid = s.get("component") if isinstance(s, dict) else None
                if isinstance(cid, str) and cid != "@assembly":
                    root_cid = cid.split("/", 1)[0]
                    if root_cid in known_ids:
                        refs.append(root_cid)
        return list(dict.fromkeys(refs))

    for i, node in enumerate(nodes):
        nid = node.get("id")
        if nid:
            deps[nid] = _collect_refs(node)
        ntype = node.get("type")
        if ntype in _ACTIVE_SKETCH_CONSUMERS:
            sk_id = node.get("sketch")
            if isinstance(sk_id, str) and sk_id in id_to_idx:
                _union(id_to_idx[sk_id], i)
            if ntype in ("sweep", "surface_sweep"):
                path_id = node.get("path")
                if isinstance(path_id, str) and path_id in id_to_idx and id_to_idx[path_id] == i - 1:
                    _union(i - 1, i)

    groups_map = {}
    for i, node in enumerate(nodes):
        r = _find(i)
        groups_map.setdefault(r, []).append(node.get("id"))
    for indices in sorted(groups_map.keys()):
        g = groups_map[indices]
        if len(g) > 1:
            unsplittable_groups.append(g)

    # Atomic contiguous units preserve exact declaration order without splitting active sketches.
    atomic_units = []
    cur = []
    cur_root = None
    for i, node in enumerate(nodes):
        r = _find(i)
        if cur and r != cur_root:
            atomic_units.append(cur)
            cur = []
        cur.append(i)
        cur_root = r
    if cur:
        atomic_units.append(cur)

    return {
        "dependencies": deps,
        "unsplittable_groups": unsplittable_groups,
        "atomic_units": [[nodes[idx].get("id") for idx in unit] for unit in atomic_units],
    }


def plan_safe_slices(graph, max_nodes=40):
    """Partition *graph* into ordered batch graphs without breaking active-sketch or seed refs.

    Each returned slice graph automatically carries `external_refs` for upstream node IDs
    referenced across slice boundaries so every slice passes `ir_schema.validate()`.
    """
    import copy

    if max_nodes < 1:
        raise ValueError("max_nodes must be >= 1")
    nodes = [n for n in (graph.get("nodes") or []) if isinstance(n, dict)]
    if not nodes:
        return []
    dep_info = analyze_node_dependencies(graph)
    id_to_node = {n["id"]: n for n in nodes if n.get("id")}
    id_to_idx = {n["id"]: i for i, n in enumerate(nodes) if n.get("id")}

    # Convert atomic unit IDs back into index spans
    units = []
    for unit_ids in dep_info["atomic_units"]:
        units.append([id_to_idx[nid] for nid in unit_ids if nid in id_to_idx])

    base_meta = {
        k: copy.deepcopy(v)
        for k, v in graph.items()
        if k not in ("nodes", "external_refs", "_applied_patches", "_bypassed_sketch_constraints")
    }
    base_ext = copy.deepcopy(graph.get("external_refs") or {})

    slices = []
    bucket = []
    for unit in units:
        if bucket and len(bucket) + len(unit) > max_nodes:
            slice_nodes = [copy.deepcopy(nodes[i]) for i in bucket]
            slice_ids = {n.get("id") for n in slice_nodes if n.get("id")}
            ext = copy.deepcopy(base_ext)
            for sn in slice_nodes:
                for ref_id in dep_info["dependencies"].get(sn.get("id"), []):
                    if ref_id not in slice_ids and ref_id in id_to_node and ref_id not in ext:
                        ext[ref_id] = {"type": id_to_node[ref_id].get("type")}
            s_obj = copy.deepcopy(base_meta)
            if ext:
                s_obj["external_refs"] = ext
            s_obj["nodes"] = slice_nodes
            s_obj["slice_index"] = len(slices)
            slices.append(s_obj)
            bucket = []
        bucket.extend(unit)
    if bucket:
        slice_nodes = [copy.deepcopy(nodes[i]) for i in bucket]
        slice_ids = {n.get("id") for n in slice_nodes if n.get("id")}
        ext = copy.deepcopy(base_ext)
        for sn in slice_nodes:
            for ref_id in dep_info["dependencies"].get(sn.get("id"), []):
                if ref_id not in slice_ids and ref_id in id_to_node and ref_id not in ext:
                    ext[ref_id] = {"type": id_to_node[ref_id].get("type")}
        s_obj = copy.deepcopy(base_meta)
        if ext:
            s_obj["external_refs"] = ext
        s_obj["nodes"] = slice_nodes
        s_obj["slice_index"] = len(slices)
        slices.append(s_obj)
    return slices


def load_batch_context(path_or_dict):
    """Load persisted cross-batch context (node_features, node_types, sketch_frames, fillet map)."""
    if isinstance(path_or_dict, dict):
        return dict(path_or_dict)
    abs_path = os.path.abspath(str(path_or_dict))
    with open(abs_path, "r", encoding="utf-8-sig") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError("batch context '%s' must be a JSON object" % abs_path)
    return data


def _extract_unconfirmed_op_id(exc):
    op_id = getattr(exc, "operation_id", None)
    if op_id:
        return str(op_id)
    msg = str(exc)
    if "operation_id=" in msg:
        tail = msg.split("operation_id=", 1)[1].strip()
        tok = tail.split()[0].rstrip(".;,")
        if tok:
            return tok
    return None


def _detect_overlapping_sketch_contours(profile):
    """Detect closed contours in a sketch profile whose 2D bounding boxes overlap.

    Covers closed primitives (circle, rectangle, ellipse, slot, slot_arc) and connected
    closed loops built from line / arc / arc_3point segments.
    """
    if not isinstance(profile, list) or not profile:
        return []
    boxes = []
    segs = []
    for prim in profile:
        if not isinstance(prim, dict) or prim.get("construction") is True:
            continue
        kind = prim.get("kind")
        if kind == "circle":
            d = prim.get("diameter")
            r = float(d) / 2.0 if isinstance(d, (int, float)) else float(prim.get("radius") or 0.0)
            if r > 0.0:
                cx = float(prim.get("cx") or 0.0)
                cy = float(prim.get("cy") or 0.0)
                boxes.append((cx - r, cy - r, cx + r, cy + r))
        elif kind == "rectangle":
            w = float(prim.get("width") or 0.0)
            h = float(prim.get("height") or 0.0)
            if w > 0.0 and h > 0.0:
                cx = float(prim.get("cx") or 0.0)
                cy = float(prim.get("cy") or 0.0)
                boxes.append((cx - w / 2.0, cy - h / 2.0, cx + w / 2.0, cy + h / 2.0))
        elif kind == "ellipse":
            cx = float(prim.get("cx") or 0.0)
            cy = float(prim.get("cy") or 0.0)
            rx = abs(float(prim.get("x1") or cx) - cx)
            ry = abs(float(prim.get("y2") or cy) - cy)
            rad = max(rx, ry)
            if rad > 0.0:
                boxes.append((cx - rx if rx > 0 else cx - rad, cy - ry if ry > 0 else cy - rad,
                              cx + rx if rx > 0 else cx + rad, cy + ry if ry > 0 else cy + rad))
        elif kind in ("slot", "slot_arc"):
            pts = []
            for px, py in (("x1", "y1"), ("x2", "y2")):
                if isinstance(prim.get(px), (int, float)) and isinstance(prim.get(py), (int, float)):
                    pts.append((float(prim[px]), float(prim[py])))
            w = float(prim.get("width") or 0.0) / 2.0
            if pts:
                xs = [p[0] for p in pts]
                ys = [p[1] for p in pts]
                boxes.append((min(xs) - w, min(ys) - w, max(xs) + w, max(ys) + w))
        elif kind in ("line", "arc", "arc_3point"):
            if all(isinstance(prim.get(k), (int, float)) for k in ("x1", "y1", "x2", "y2")):
                pts = [(float(prim["x1"]), float(prim["y1"])), (float(prim["x2"]), float(prim["y2"]))]
                if kind == "arc_3point" and isinstance(prim.get("xm"), (int, float)) and isinstance(prim.get("ym"), (int, float)):
                    pts.append((float(prim["xm"]), float(prim["ym"])))
                segs.append(pts)

    # Group connected open segments into closed loops
    def _near(a, b, tol=1e-5):
        return (a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 <= tol * tol

    used = [False] * len(segs)
    for i in range(len(segs)):
        if used[i]:
            continue
        used[i] = True
        comp_pts = list(segs[i])
        stack = [segs[i][0], segs[i][1]]
        changed = True
        while changed:
            changed = False
            for j in range(len(segs)):
                if used[j]:
                    continue
                if any(_near(segs[j][0], s) or _near(segs[j][1], s) for s in stack):
                    used[j] = True
                    comp_pts.extend(segs[j])
                    stack.extend([segs[j][0], segs[j][1]])
                    changed = True
        if len(comp_pts) >= 4:
            xs = [p[0] for p in comp_pts]
            ys = [p[1] for p in comp_pts]
            if max(xs) - min(xs) > 1e-6 and max(ys) - min(ys) > 1e-6:
                boxes.append((min(xs), min(ys), max(xs), max(ys)))

    overlaps = []
    for i in range(len(boxes)):
        ax0, ay0, ax1, ay1 = boxes[i]
        for j in range(i + 1, len(boxes)):
            bx0, by0, bx1, by1 = boxes[j]
            if (min(ax1, bx1) - max(ax0, bx0) > 1e-6) and (min(ay1, by1) - max(ay0, by0) > 1e-6):
                overlaps.append((i, j))
    return overlaps


def compile_and_run(port, graph, *, require_sketch_frame=False,
                    checkpoint_path=None, resume=False, doc_registry=None,
                    patch=None, prior_context=None,
                    _subassembly_cache=None, _doc_key_map=None,
                    _visiting_doc_keys=None, _depth=0):
    t_run_start = time.monotonic()
    result = CompileResult()
    if patch is not None:
        try:
            patch_obj = json.load(open(patch, "r", encoding="utf-8-sig")) if isinstance(patch, str) else patch
            graph, _ = apply_ir_patch(graph, patch_obj)
        except Exception as pex:
            result.status = "FAILED"
            result.error = {"code": "INVALID_PATCH", "message": str(pex)}
            result.elapsed_s = round(time.monotonic() - t_run_start, 3)
            return result

    ctx_obj = None
    if prior_context is not None:
        try:
            ctx_obj = load_batch_context(prior_context)
        except Exception as cex:
            result.status = "FAILED"
            result.error = {"code": "INVALID_CONTEXT", "message": str(cex)}
            result.elapsed_s = round(time.monotonic() - t_run_start, 3)
            return result

    graph = normalize_crosscad_ir(graph)
    if isinstance(graph.get("_applied_patches"), list) and graph["_applied_patches"]:
        result.applied_patches = list(graph["_applied_patches"])
    if isinstance(graph.get("_bypassed_sketch_constraints"), list) and graph["_bypassed_sketch_constraints"]:
        result.bypassed_sketch_constraints = list(graph["_bypassed_sketch_constraints"])
        result.warnings.append(
            "FROZEN_SKETCH_CONSTRAINTS_BYPASSED: bypassed parametric constraints/dimensions on %d frozen sketch(es)"
            % len(result.bypassed_sketch_constraints)
        )

    # Auto-synthesize external_refs for validation when prior_context supplies upstream node types.
    if ctx_obj and isinstance(ctx_obj.get("node_types"), dict):
        merged_ext = dict(graph.get("external_refs") or {})
        for eid, etype in ctx_obj["node_types"].items():
            if eid not in merged_ext and etype:
                merged_ext[eid] = {"type": etype, "feature_name": (ctx_obj.get("node_features") or {}).get(eid)}
        if merged_ext:
            graph["external_refs"] = merged_ext

    # S7 (v0.17.0): Large-assembly preflight advisory (>=50 components or >=100 mates).
    comp_cnt = sum(1 for n in graph.get("nodes", []) if n.get("type") == "component")
    mate_cnt = sum(1 for n in graph.get("nodes", []) if n.get("type") == "mate")
    if comp_cnt >= 50 or mate_cnt >= 100:
        result.warnings = getattr(result, "warnings", [])
        if not checkpoint_path:
            result.warnings.append(
                "LARGE_ASSEMBLY_ADVISORY: %d components / %d mates — recommend defer_mate_rebuild=True, checkpoint_path, and HTTP_TIMEOUT>=1800."
                % (comp_cnt, mate_cnt)
            )

    # 1) Structural validation. If it fails, NO execution call is made.
    errors = validate(graph, require_sketch_frame=require_sketch_frame, doc_registry=doc_registry)
    if errors:
        result.status = "FAILED"
        result.error = {"code": "VALIDATION_FAILED", "message": "; ".join(errors)}
        result.elapsed_s = round(time.monotonic() - t_run_start, 3)
        return result

    # v0.28.0 (N12): Pure-Python static 2D sketch contour pre-check.
    geom_warnings = check_sketch_geometry_warnings(graph)
    if geom_warnings:
        result.warnings = getattr(result, "warnings", [])
        for gw in geom_warnings:
            result.warnings.append("%s (%s): %s" % (gw["code"], gw["node_id"], gw["message"]))
        if graph.get("strict_contours") is True:
            blocking = [gw for gw in geom_warnings if gw["code"] in ("OVERLAPPING_COLLINEAR_SEGMENTS", "SELF_INTERSECTING_CONTOUR")]
            if blocking:
                result.status = "FAILED"
                result.error = {
                    "code": "OVERLAPPING_CONTOUR_SEGMENTS",
                    "message": "; ".join("%s (%s): %s" % (b["code"], b["node_id"], b["message"]) for b in blocking),
                }
                result.elapsed_s = round(time.monotonic() - t_run_start, 3)
                return result

    # SW-03: Resolve extrude_direction_basis & SW-02: warn on ignored non-SW extensions_used.
    extrude_basis, basis_warn = _resolve_extrude_direction_basis(graph)
    if basis_warn and basis_warn not in result.warnings:
        result.warnings.append(basis_warn)
    for ns in graph.get("extensions_used") or []:
        if isinstance(ns, str) and ns != "solidworks":
            ew = f"graph: EXTENSION_IGNORED:{ns}"
            if ew not in result.warnings:
                result.warnings.append(ew)

    nodes = list(graph["nodes"])
    # Helical sweep-cut near-tangent guard/snap (prevents InsertCutSwept5 kernel hangs on 40 nm–10 um gaps).
    _pre_sweep_warnings = {}
    for _sw_idx, _sw_node in enumerate(nodes):
        if not isinstance(_sw_node, dict) or _sw_node.get("type") != "sweep" or _sw_node.get("operation") != "cut":
            continue
        _eps = float(_sw_node.get("near_tangent_eps") or 1.5e-5)
        _nt = analyze_helical_sweep_near_tangent({"nodes": nodes}, _sw_node, eps=_eps)
        if not _nt:
            continue
        _pol = _sw_node.get("near_tangent_policy")
        if _pol is None:
            if graph.get("auto_generated") is True or _sw_node.get("via_boss_then_subtract") is True:
                _pol = "snap"
            else:
                _pol = "guard"
        _sw_id = _sw_node.get("id") or f"nodes[{_sw_idx}]"
        if _pol == "guard":
            result.status = "FAILED"
            result.error = {
                "code": "PROFILE_PATH_NEAR_TANGENT_SNAP_REQUIRED",
                "node_id": _sw_id,
                "node_type": "sweep",
                "message": (
                    f"sweep cut '{_sw_id}' has {len(_nt['offending'])} profile vertex/vertices within "
                    f"{_nt['min_gap_m']:.3e} m of helix '{_nt['helix_id']}' radius {_nt['helix_radius_m']:.6f} m "
                    f"(eps={_eps:.3e} m). InsertCutSwept5 (and un-snapped via_boss_then_subtract combine) can hang "
                    "on near-tangent boolean slivers. Set near_tangent_policy='snap' (recommended) or "
                    "near_tangent_policy='allow'."
                ),
                "near_tangent": _nt,
            }
            result.elapsed_s = round(time.monotonic() - t_run_start, 3)
            return result
        if _pol == "snap":
            _prof_id = _nt["profile_sketch_id"]
            for _pi, _pn in enumerate(nodes):
                if isinstance(_pn, dict) and _pn.get("id") == _prof_id:
                    _snapped_sk, _scount = snap_helical_sweep_profile(_pn, _nt)
                    nodes[_pi] = _snapped_sk
                    _wmsg = (
                        f"HELIX_NEAR_TANGENT_SNAPPED: snapped {_scount} vertex/vertices of sketch "
                        f"'{_prof_id}' onto helix '{_nt['helix_id']}' radius {_nt['helix_radius_m']:.6f} m "
                        f"(min_gap={_nt['min_gap_m']:.3e} m). Note: snapping eliminates degenerate zero-area "
                        "sliver faces that may exist on an unsnapped source part, so face/edge counts can be "
                        "slightly lower; use compare_parts(..., detail='faces', ignore_zero_area_faces=True) "
                        "or verification_policy='geometry_equivalent' to verify equivalence."
                    )
                    result.warnings.append(f"node {_sw_id}: {_wmsg}")
                    _pre_sweep_warnings.setdefault(_sw_id, []).append(_wmsg)
                    break
        elif _pol == "allow":
            _wmsg = (
                f"HELIX_NEAR_TANGENT_ALLOWED: {len(_nt['offending'])} vertex/vertices within "
                f"{_nt['min_gap_m']:.3e} m of helix '{_nt['helix_id']}' radius {_nt['helix_radius_m']:.6f} m"
            )
            result.warnings.append(f"node {_sw_id}: {_wmsg}")
            _pre_sweep_warnings.setdefault(_sw_id, []).append(_wmsg)
    result.nodes_total = len(nodes)

    # 2) Seed state_version from the authoritative source (also the basis for the post-run resync).
    server_instance = None
    try:
        if hasattr(port, "get_server_info") and getattr(port, "supports_live_reconcile", False):
            _sinfo = port.get_server_info()
            sv = int(_sinfo["stateVersion"])
            server_instance = _sinfo.get("server_instance")
        else:
            sv = port.get_state()
    except Exception as ex:
        result.status = "FAILED"
        result.error = {"code": "STATE_SEED_FAILED", "message": str(ex)}
        return result

    # 3) Run nodes in order. node_features records each node's CREATED feature name (the last
    # non-empty cadState.features[0] among its ops) so later nodes can reference it by node id
    # (lowering.node_feature — e.g. a circular_pattern's seed), localization-proof.
    node_features = {}
    node_types = {}
    node_defs = {}
    fillet_feature_to_node = {}
    prev_solid_volume = None
    missing_dir_nodes = []
    use_ir_normal = graph.get("sketch_normal_reference") == "ir_frame"
    graph_fillet_policy = graph.get("fillet_policy") or "legacy"
    sketch_normal_flipped = {}    # sketch node id -> True when measured_frame normal is anti-parallel to canonical datum normal
    sketch_declared_normals = {}  # SW-03: sketch node id -> unit normal from declared sketch.frame
    sketch_measured_normals = {}  # SW-03: sketch node id -> unit normal from create_sketch measured_frame
    sketch_measured_frames = {}   # PR #4: sketch node id -> measured native SW frame dict
    sketch_frame_fns = {}         # v0.9.16: sketch node id -> 2D frame transform fn (revolve.axis & extrude.region_anchors)
    sketch_frames_meta = {}       # checkpoint v2: persist frame metadata so resume restores transform & normal flip
    component_entity_cache = {}
    nested_child_features = {}
    subassembly_cache = {} if _subassembly_cache is None else _subassembly_cache
    doc_key_map = {} if _doc_key_map is None else _doc_key_map
    visiting_doc_keys = set() if _visiting_doc_keys is None else set(_visiting_doc_keys)
    ckpt_file = os.path.abspath(checkpoint_path) if checkpoint_path else None
    _hash_graph = {
        k: v for k, v in graph.items()
        if k not in ("_applied_patches", "_bypassed_sketch_constraints")
    }
    graph_sha = hashlib.sha256(
        json.dumps(_hash_graph, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest() if ckpt_file else None

    # Pre-seed cross-batch references from external_refs and/or prior_context.
    if isinstance(graph.get("external_refs"), dict):
        for _eid, _ev in graph["external_refs"].items():
            if isinstance(_ev, dict):
                if _ev.get("type"):
                    node_types[_eid] = _ev["type"]
                if _ev.get("feature_name"):
                    node_features[_eid] = _ev["feature_name"]
                if isinstance(_ev.get("frame"), dict):
                    sketch_frames_meta[_eid] = dict(_ev["frame"])
            elif isinstance(_ev, str):
                node_types[_eid] = _ev
    if ctx_obj:
        if isinstance(ctx_obj.get("node_features"), dict):
            node_features.update(ctx_obj["node_features"])
        if isinstance(ctx_obj.get("node_types"), dict):
            node_types.update(ctx_obj["node_types"])
        if isinstance(ctx_obj.get("fillet_feature_to_node"), dict):
            fillet_feature_to_node.update(ctx_obj["fillet_feature_to_node"])
        if isinstance(ctx_obj.get("sketch_frames"), dict):
            for _sk_id, _sf in ctx_obj["sketch_frames"].items():
                if not isinstance(_sf, dict):
                    continue
                sketch_frames_meta[_sk_id] = dict(_sf)
                if _sf.get("flipped") is True:
                    sketch_normal_flipped[_sk_id] = True
                _ref_f = _sf.get("ref_frame")
                _meas_f = _sf.get("measured_frame")
                if isinstance(_ref_f, dict) and isinstance(_meas_f, dict):
                    _fn, _mir = _sketch_frame_transform(_ref_f, _meas_f)
                    if _fn is not None:
                        sketch_frame_fns[_sk_id] = _fn
    is_assembly_graph = any(isinstance(n, dict) and n.get("type") in ("component", "mate") for n in nodes)
    start_idx = 0
    last_completed_id = None
    resume_pending_node = None
    resume_completed_sub_ops = {}  # op_index -> receipt dict (for single pending_node recovery)
    resume_active_sketch = None

    if ckpt_file:
        result.checkpoint_path = ckpt_file
        if resume and os.path.isfile(ckpt_file):
            try:
                with open(ckpt_file, "r", encoding="utf-8-sig") as fh:
                    ck = json.load(fh)
            except Exception as ex:
                result.status = "FAILED"
                result.error = {"code": "CHECKPOINT_INVALID", "message": "failed to read checkpoint '%s': %s" % (ckpt_file, ex)}
                return result
            if ck.get("graph_sha256") != graph_sha:
                result.status = "FAILED"
                result.error = {
                    "code": "CHECKPOINT_GRAPH_MISMATCH",
                    "message": "checkpoint '%s' belongs to a different graph (hash mismatch); pass resume=False to start fresh" % ckpt_file,
                }
                return result
            start_idx = int(ck.get("completed_nodes") or 0)
            last_completed_id = ck.get("last_completed_id")
            if isinstance(ck.get("node_features"), dict):
                node_features.update(ck["node_features"])
            if isinstance(ck.get("fillet_feature_to_node"), dict):
                fillet_feature_to_node.update(ck["fillet_feature_to_node"])
            ck_doc = ck.get("document") or ck.get("active_document")
            if ck_doc:
                result.active_document = ck_doc
            if isinstance(ck.get("sketch_frames"), dict):
                for sk_id, sf in ck["sketch_frames"].items():
                    if not isinstance(sf, dict):
                        continue
                    sketch_frames_meta[sk_id] = dict(sf)
                    if sf.get("flipped") is True:
                        sketch_normal_flipped[sk_id] = True
                    ref_f = sf.get("ref_frame")
                    meas_f = sf.get("measured_frame")
                    if isinstance(ref_f, dict) and isinstance(meas_f, dict):
                        fn, _mir = _sketch_frame_transform(ref_f, meas_f)
                        if fn is not None:
                            sketch_frame_fns[sk_id] = fn

            for prev_node in nodes[:start_idx]:
                pid = prev_node.get("id")
                if pid:
                    node_defs[pid] = prev_node
                    if prev_node.get("type"):
                        node_types[pid] = prev_node.get("type")
                result.node_log.append({
                    "id": pid,
                    "type": prev_node.get("type"),
                    "status": "SKIPPED_RESUMED",
                    "feature_name": node_features.get(pid),
                    "ops": [],
                })
            result.nodes_completed = start_idx

            if getattr(port, "supports_live_reconcile", False) and hasattr(port, "probe_resume_model"):
                probe = port.probe_resume_model(sv, is_assembly=is_assembly_graph)
                if probe.get("server_instance"):
                    server_instance = probe["server_instance"]
                if isinstance(probe.get("state_version"), int):
                    sv = probe["state_version"]
                live_doc = probe.get("active_document")
                resume_active_sketch = probe.get("active_sketch")

                # Check 2: Active document identity must match checkpoint document.
                if ck_doc and _norm_doc_title(ck_doc) != _norm_doc_title(live_doc):
                    result.status = "FAILED"
                    result.resume_from_node = ck.get("pending_node") or (nodes[start_idx].get("id") if start_idx < len(nodes) else None)
                    result.error = {
                        "code": "CHECKPOINT_DOCUMENT_MISMATCH",
                        "message": (
                            "checkpoint targets document '%s' but active SolidWorks document is '%s'; "
                            "refusing unsafe resume" % (ck_doc, live_doc or "<none>")
                        ),
                    }
                    result.final_state_version = sv
                    return result
                if probe.get("error"):
                    result.status = "FAILED"
                    result.error = {
                        "code": "RESUME_UNSAFE",
                        "message": "failed to probe active SolidWorks model before resume: %s" % probe["error"],
                    }
                    result.final_state_version = sv
                    return result

                # Check 3: Verify previously recorded features/sketches/refs still exist on part models.
                live_features = probe.get("features") or []
                if not is_assembly_graph and node_features:
                    live_names = {str(f.get("name")) for f in live_features if isinstance(f, dict) and f.get("name")}
                    _ABSORBABLE_SURFACE_TYPES = {
                        "ruled_surface", "untrim_surface", "trim_surface",
                        "surface_offset", "surface_extend", "knit_surface",
                        "delete_face", "split_body",
                    }
                    last_feat_nm = node_features.get(last_completed_id) if last_completed_id else None
                    last_feat_alive = bool(
                        last_feat_nm
                        and (str(last_feat_nm) in live_names or _base_feat_name(last_feat_nm) in live_names)
                    )
                    present_cnt = sum(
                        1 for fv in node_features.values()
                        if fv and (str(fv) in live_names or _base_feat_name(fv) in live_names)
                    )
                    allow_absorbed_surface = (
                        last_feat_alive
                        and len(node_features) >= 4
                        and present_cnt >= int(0.9 * len(node_features))
                    )
                    missing_refs = [
                        (nid_k, fname_v)
                        for nid_k, fname_v in node_features.items()
                        if fname_v
                        and str(fname_v) not in live_names
                        and _base_feat_name(fname_v) not in live_names
                        and not (
                            allow_absorbed_surface
                            and nid_k != last_completed_id
                            and node_types.get(nid_k) in _ABSORBABLE_SURFACE_TYPES
                        )
                    ]
                    if missing_refs:
                        result.status = "FAILED"
                        result.resume_from_node = missing_refs[0][0]
                        result.error = {
                            "code": "CHECKPOINT_MODEL_DRIFT",
                            "message": "recorded prior feature(s) missing from active model: %s" % (
                                ", ".join("%s=%s" % pair for pair in missing_refs[:8])
                            ),
                        }
                        result.final_state_version = sv
                        return result

                pending_node_id = ck.get("pending_node")
                pending_op_id = ck.get("operation_id")
                pending_op_idx = ck.get("pending_op_index")
                ck_server = ck.get("server_instance")
                same_server = bool(ck_server and server_instance and ck_server == server_instance)
                ck_sub_ops = ck.get("completed_sub_ops") if isinstance(ck.get("completed_sub_ops"), list) else []

                if not is_assembly_graph and (start_idx < len(nodes) or pending_node_id):
                    trailing = _compute_trailing_unaccounted(
                        live_features,
                        node_features.values(),
                        allow_skip_leading_defaults=(start_idx == 0),
                    )
                    trailing_names = [f["name"] for f in trailing]
                    last_known_feat = node_features.get(last_completed_id) if last_completed_id else None

                    if pending_node_id and start_idx < len(nodes) and nodes[start_idx].get("id") == pending_node_id:
                        pnode = nodes[start_idx]
                        p_type = pnode.get("type")
                        saved_subs = {}
                        for entry in ck_sub_ops:
                            if isinstance(entry, dict) and isinstance(entry.get("op_index"), int) and isinstance(entry.get("receipt"), dict):
                                saved_subs[entry["op_index"]] = entry["receipt"]

                        if pending_op_id and same_server and hasattr(port, "get_operation_status"):
                            try:
                                op_receipt = port.get_operation_status(pending_op_id)
                            except Exception:
                                op_receipt = {"status": "UNKNOWN"}
                            r_status = op_receipt.get("status")
                            if r_status == "RUNNING":
                                result.status = "FAILED"
                                result.resume_from_node = pending_node_id
                                result.error = {
                                    "code": "OPERATION_STILL_RUNNING",
                                    "message": "pending node '%s' (operation_id=%s) is still RUNNING; wait and retry resume" % (pending_node_id, pending_op_id),
                                    "node_id": pending_node_id,
                                    "operation_id": pending_op_id,
                                }
                                result.final_state_version = sv
                                return result
                            if r_status in ("COMPLETED", "DUPLICATE"):
                                saved_subs[int(pending_op_idx or 0)] = op_receipt
                                resume_pending_node = pending_node_id
                                resume_completed_sub_ops = saved_subs
                                result.warnings.append(
                                    "resume recovered completed op %s (op_index=%s) for node '%s'"
                                    % (pending_op_id, pending_op_idx, pending_node_id)
                                )
                            elif r_status == "FAILED":
                                if not saved_subs and not trailing:
                                    result.warnings.append(
                                        "resume cleared failed op %s with no model side effects; replaying node '%s'"
                                        % (pending_op_id, pending_node_id)
                                    )
                                elif saved_subs:
                                    resume_pending_node = pending_node_id
                                    resume_completed_sub_ops = saved_subs
                                else:
                                    result.status = "FAILED"
                                    result.resume_from_node = pending_node_id
                                    result.error = {
                                        "code": "RESUME_UNSAFE",
                                        "message": (
                                            "pending node '%s' failed but model has unaccounted trailing feature(s): %s "
                                            "(last_completed_feature=%s)" % (pending_node_id, trailing_names, last_known_feat)
                                        ),
                                        "node_id": pending_node_id,
                                        "unaccounted_features": trailing_names,
                                        "last_completed_feature": last_known_feat,
                                    }
                                    result.final_state_version = sv
                                    return result
                            else:
                                # UNKNOWN receipt on same server -> fall through to tree reconciliation
                                pending_op_id = None

                        if pending_op_id is None or not same_server:
                            # Service restarted or receipt UNKNOWN: reconcile against live SolidWorks tree.
                            if not saved_subs and len(trailing) == 1 and not resume_active_sketch and _feature_type_matches_node(p_type, trailing[0].get("type")):
                                claimed_name = trailing[0]["name"]
                                node_features[pending_node_id] = claimed_name
                                node_defs[pending_node_id] = pnode
                                last_completed_id = pending_node_id
                                result.node_log.append({
                                    "id": pending_node_id,
                                    "type": p_type,
                                    "status": "COMPLETED_RECONCILED",
                                    "feature_name": claimed_name,
                                    "ops": [],
                                })
                                result.nodes_completed += 1
                                start_idx += 1
                                result.warnings.append(
                                    "resume reconciled node '%s' to existing trailing feature '%s' after server restart/UNKNOWN receipt"
                                    % (pending_node_id, claimed_name)
                                )
                                _save_checkpoint(ckpt_file, _build_checkpoint_payload(
                                    graph_sha=graph_sha,
                                    active_document=result.active_document,
                                    server_instance=server_instance,
                                    completed_nodes=result.nodes_completed,
                                    nodes_total=result.nodes_total,
                                    last_completed_id=last_completed_id,
                                    node_features=node_features,
                                    state_version=sv,
                                    sketch_frames=sketch_frames_meta,
                                ))
                            elif not saved_subs and len(trailing) == 0 and not resume_active_sketch:
                                result.warnings.append(
                                    "resume found no unaccounted geometry for pending node '%s' after restart/UNKNOWN; safe to rerun"
                                    % pending_node_id
                                )
                            else:
                                result.status = "FAILED"
                                result.resume_from_node = pending_node_id
                                result.error = {
                                    "code": "RESUME_UNSAFE",
                                    "message": (
                                        "cannot safely reconcile pending node '%s' (server_changed=%s, active_sketch=%s, "
                                        "last_completed_feature=%s, unaccounted_features=%s)"
                                        % (pending_node_id, not same_server, resume_active_sketch, last_known_feat, trailing_names)
                                    ),
                                    "node_id": pending_node_id,
                                    "unaccounted_features": trailing_names,
                                    "last_completed_feature": last_known_feat,
                                }
                                result.final_state_version = sv
                                return result
                    elif trailing:
                        # When pending_node is null (cleanly completed checkpoint), composite surfacing ops
                        # (e.g. mutual trim deleting un-picked tool bodies via DeleteBody) may record the
                        # primary body/split feature while leaving internal cleanup sub-features after it.
                        _CLEAN_INTERNAL_SUBFEATURE_TYPES = {
                            "DeleteBody", "SewRefSurface", "DelFace", "PLine",
                            "RefPlane", "3DProfileFeature", "ProfileFeature",
                        }
                        if not pending_node_id and all(
                            str(tf.get("type") or "") in _CLEAN_INTERNAL_SUBFEATURE_TYPES for tf in trailing
                        ):
                            result.warnings.append(
                                "resume accepted %d internal surfacing sub-feature(s) %s after clean checkpoint '%s'"
                                % (len(trailing), trailing_names, last_known_feat)
                            )
                        else:
                            # No matching pending_node recorded, yet model has extra trailing features after last_completed_id
                            result.status = "FAILED"
                            result.resume_from_node = nodes[start_idx].get("id") if start_idx < len(nodes) else None
                            result.error = {
                                "code": "RESUME_UNSAFE",
                                "message": (
                                    "model contains unaccounted trailing feature(s) %s after last_completed_feature=%s; "
                                    "refusing duplicate replay" % (trailing_names, last_known_feat)
                                ),
                                "unaccounted_features": trailing_names,
                                "last_completed_feature": last_known_feat,
                            }
                            result.final_state_version = sv
                            return result

            if start_idx >= len(nodes) and not resume_pending_node:
                result.status = "COMPLETED"
                result.final_state_version = sv
                result.elapsed_s = round(time.monotonic() - t_run_start, 3)
                return result

    defer_mate_rebuild = bool(graph.get("defer_mate_rebuild"))
    last_mate_idx = max((i for i, n in enumerate(nodes) if isinstance(n, dict) and n.get("type") == "mate"), default=-1)

    # v0.21.0 (P1-10): When resuming an assembly graph from checkpoint, query live components
    # already present in the active assembly so any component inserted right before a connection
    # drop (before the checkpoint was flushed) is reconciled idempotently instead of duplicated.
    unclaimed_existing_comps = []
    if resume and start_idx < len(nodes) and any(
        isinstance(n, dict) and n.get("type") == "component" for n in nodes[start_idx:]
    ):
        try:
            _comp_resp = port.execute("analyze_assembly", {"analysis_type": "components"}, sv)
            if isinstance(_comp_resp, dict) and _comp_resp.get("status") == "COMPLETED":
                _feats = (_comp_resp.get("cadState") or {}).get("features") or []
                if _feats:
                    _payload = json.loads(_feats[0])
                    _claimed_names = {str(v) for v in node_features.values() if v}
                    for _c in (_payload.get("components") or []):
                        if isinstance(_c, dict) and _c.get("name") and str(_c["name"]) not in _claimed_names:
                            unclaimed_existing_comps.append(_c)
        except Exception:
            unclaimed_existing_comps = []

    def _comp_stem(raw_path_or_name):
        if not raw_path_or_name:
            return ""
        base = os.path.basename(str(raw_path_or_name).replace("\\", "/"))
        stem = os.path.splitext(base)[0]
        # Strip SW occurrence suffix "-1", "-2" when falling back to component name
        if "-" in stem and stem.rsplit("-", 1)[-1].isdigit():
            stem = stem.rsplit("-", 1)[0]
        return stem.lower()

    def _match_existing_component(cnode):
        if not unclaimed_existing_comps:
            return None
        src = cnode.get("source") if isinstance(cnode.get("source"), dict) else {}
        target_stem = _comp_stem(src.get("path") or cnode.get("subassembly_artifact") or "")
        if not target_stem:
            return None
        xf = cnode.get("transform")
        pos = cnode.get("position")
        if isinstance(xf, (list, tuple)) and len(xf) >= 12:
            tx, ty, tz = float(xf[9]), float(xf[10]), float(xf[11])
            rot = [float(xf[k]) for k in range(9)]
        elif isinstance(pos, (list, tuple)) and len(pos) >= 3:
            tx, ty, tz = float(pos[0]), float(pos[1]), float(pos[2])
            rot = None
        else:
            tx, ty, tz = 0.0, 0.0, 0.0
            rot = None
        for ci, existing in enumerate(unclaimed_existing_comps):
            ex_stem = _comp_stem(existing.get("path") or existing.get("name") or "")
            if ex_stem != target_stem:
                continue
            ex_xf = existing.get("transform")
            if isinstance(ex_xf, (list, tuple)) and len(ex_xf) >= 12:
                dist = (
                    (float(ex_xf[9]) - tx) ** 2
                    + (float(ex_xf[10]) - ty) ** 2
                    + (float(ex_xf[11]) - tz) ** 2
                ) ** 0.5
                if dist > 1e-4:
                    continue
                if rot is not None:
                    max_r = max(abs(float(ex_xf[k]) - rot[k]) for k in range(9))
                    if max_r > 1e-3:
                        continue
            return unclaimed_existing_comps.pop(ci)
        return None

    batch_comp_setting = graph.get("batch_components")
    batch_comp_min = 2 if batch_comp_setting is True else 3
    batch_comp_chunk = max(2, int(graph.get("component_batch_size") or 25))
    skip_until_idx = -1

    def _is_batchable_component(cnode):
        if not isinstance(cnode, dict) or cnode.get("type") != "component":
            return False
        if cnode.get("subassembly_graph") is not None or cnode.get("subassembly_artifact") is not None:
            return False
        src = cnode.get("source")
        if not (isinstance(src, dict) and isinstance(src.get("path"), str) and src["path"].strip()):
            return False
        if src["path"].strip().lower().endswith(".json"):
            return False
        return isinstance(cnode.get("transform"), (list, tuple)) and len(cnode["transform"]) >= 13

    def _component_batch_spec(cnode):
        tr = [float(v) for v in cnode["transform"][:13]]
        if cnode.get("rotation_order") == "column_major":
            tr = [tr[0], tr[3], tr[6], tr[1], tr[4], tr[7], tr[2], tr[5], tr[8], tr[9], tr[10], tr[11], tr[12]]
        spec = {
            "file_path": cnode["source"]["path"].strip(),
            "transform": tr,
            "fixed": cnode.get("fixed") is True,
        }
        if cnode.get("config"):
            spec["config"] = cnode["config"]
        if cnode.get("instance_name"):
            spec["instance_name"] = str(cnode["instance_name"]).strip()
        return spec

    def _parse_batch_comp_names(resp, expected_n):
        feats = ((resp.get("cadState") or {}).get("features")) or []
        if not isinstance(feats, list) or not feats:
            return None
        # SolidWorksService.InsertComponents emits 4 strings per component:
        # [Name2, "fixed=...", "config=...", "transform=..."]
        if len(feats) == expected_n * 4:
            names = [str(feats[i * 4]) for i in range(expected_n)]
            if all(n and not n.startswith(("fixed=", "config=", "transform=")) for n in names):
                return names
        if len(feats) == expected_n and all(
            isinstance(x, str) and x and not x.startswith(("fixed=", "config=", "transform=")) for x in feats
        ):
            return list(feats)
        return None

    for idx_node in range(start_idx, len(nodes)):
        if idx_node < skip_until_idx:
            continue
        node = nodes[idx_node]
        nid = node.get("id")
        ntype = node.get("type")
        if nid:
            node_defs[nid] = node
            if ntype:
                node_types[nid] = ntype
        if ntype == "component" and unclaimed_existing_comps:
            matched_existing = _match_existing_component(node)
            if matched_existing is not None:
                existing_name = str(matched_existing["name"])
                if nid:
                    node_features[nid] = existing_name
                result.node_log.append({
                    "id": nid,
                    "type": ntype,
                    "status": "SKIPPED_IDEMPOTENT",
                    "feature_name": existing_name,
                    "ops": [],
                })
                result.nodes_completed += 1
                if ckpt_file:
                    _save_checkpoint(ckpt_file, {
                        "graph_sha256": graph_sha,
                        "active_document": result.active_document,
                        "completed_nodes": result.nodes_completed,
                        "nodes_total": result.nodes_total,
                        "node_features": node_features,
                    })
                continue

        # v0.23.0: Batch consecutive independent component nodes via insert_components
        # (up to component_batch_size, default 25) for large assembly speedup while preserving
        # resume=True idempotency and exact per-node fallback on any batch failure.
        if batch_comp_setting is not False and not unclaimed_existing_comps and _is_batchable_component(node):
            batch_nodes = [node]
            scan_i = idx_node + 1
            while scan_i < len(nodes) and len(batch_nodes) < batch_comp_chunk and _is_batchable_component(nodes[scan_i]):
                batch_nodes.append(nodes[scan_i])
                scan_i += 1
            if len(batch_nodes) >= batch_comp_min:
                t_batch_start = time.monotonic()
                specs = [_component_batch_spec(bn) for bn in batch_nodes]
                try:
                    b_resp = port.execute("insert_components", {"components_json": json.dumps(specs)}, sv)
                except Exception:
                    b_resp = None
                b_names = _parse_batch_comp_names(b_resp, len(batch_nodes)) if isinstance(b_resp, dict) and b_resp.get("status") == "COMPLETED" else None
                if b_names is not None:
                    result.exec_calls += 1
                    new_sv = b_resp.get("stateVersion")
                    if isinstance(new_sv, int):
                        sv = new_sv
                    cad_doc = ((b_resp.get("cadState") or {}).get("activeDocument"))
                    if cad_doc:
                        result.active_document = cad_doc
                    per_node_s = round((time.monotonic() - t_batch_start) / len(batch_nodes), 3)
                    for bn, cname in zip(batch_nodes, b_names):
                        bnid = bn.get("id")
                        if bnid:
                            node_defs[bnid] = bn
                            node_features[bnid] = cname
                        result.node_log.append({
                            "id": bnid,
                            "type": "component",
                            "status": "COMPLETED",
                            "feature_name": cname,
                            "batched": True,
                            "elapsed_s": per_node_s,
                            "ops": [{"tool": "insert_components", "note": "batched %d components" % len(batch_nodes), "state_version": sv}],
                        })
                        result.nodes_completed += 1
                    if ckpt_file:
                        try:
                            _save_checkpoint(ckpt_file, {
                                "graph_sha256": graph_sha,
                                "active_document": result.active_document,
                                "completed_nodes": result.nodes_completed,
                                "nodes_total": result.nodes_total,
                                "last_completed_id": batch_nodes[-1].get("id"),
                                "node_features": node_features,
                                "state_version": sv,
                            })
                        except OSError as ck_ex:
                            result.warnings.append("checkpoint write warning: %s" % ck_ex)
                    skip_until_idx = idx_node + len(batch_nodes)
                    continue
        # v0.18.2: Sketches used as curve_pattern.curve or sweep.path MUST NOT use AddToDB batching
        # (add_sketch_entities), because SolidWorks AddToDB skips automatic endpoint merging and breaks
        # continuous path chains for ICurveDrivenPatternFeatureData (fixes Belt3/Belt4 regression).
        curve_path_sketches = {
            n.get("curve") for n in nodes if isinstance(n, dict) and n.get("type") == "curve_pattern" and n.get("curve")
        } | {
            n.get("path") for n in nodes if isinstance(n, dict) and n.get("type") in ("sweep", "surface_sweep") and n.get("path")
        }
        rec = {"id": nid, "type": ntype, "status": "PENDING", "ops": []}
        t_node_start = time.monotonic()
        try:
            resolved_subasm_path = None
            if ntype == "base_brep":
                _pkg_dir = graph.get("_package_dir") or ""
                _step_rel = str(node.get("step_file") or "").strip()
                if not _pkg_dir:
                    raise ValueError("base_brep requires base_dir or graph_file directory to resolve step_file")
                _base_abs = os.path.abspath(_pkg_dir)
                _step_abs = os.path.abspath(os.path.join(_base_abs, _step_rel))
                if os.path.commonpath([_base_abs, _step_abs]) != _base_abs:
                    raise ValueError(f"base_brep step_file escapes base_dir: {_step_rel!r}")
                if not os.path.isfile(_step_abs):
                    raise FileNotFoundError(f"base_brep step_file not found: {_step_abs}")
                _h = hashlib.sha256()
                with open(_step_abs, "rb") as _sfh:
                    for _chunk in iter(lambda: _sfh.read(65536), b""):
                        _h.update(_chunk)
                _actual_sha = _h.hexdigest()
                _want_sha = str(node.get("step_sha256") or "").lower()
                if _actual_sha.lower() != _want_sha:
                    raise ValueError(f"base_brep step_sha256 mismatch: expected {_want_sha}, got {_actual_sha}")
                _bb_resp = port.execute("open_document", {"file_path": _step_abs}, sv)
                result.exec_calls += 1
                if not isinstance(_bb_resp, dict) or _bb_resp.get("status") != "COMPLETED":
                    _bb_err = (_bb_resp.get("error") if isinstance(_bb_resp, dict) else None) or {}
                    result.status = "FAILED"
                    result.error = {"code": _bb_err.get("code") or "BASE_BREP_OPEN_FAILED", "message": _bb_err.get("message") or str(_bb_resp)}
                    rec["status"] = "FAILED"
                    result.node_log.append(rec)
                    result.final_state_version = sv
                    result.elapsed_s = round(time.monotonic() - t_run_start, 3)
                    return result
                _new_sv = _bb_resp.get("stateVersion")
                if isinstance(_new_sv, int):
                    sv = _new_sv
                _cad_doc = (_bb_resp.get("cadState") or {}).get("activeDocument")
                if _cad_doc:
                    result.active_document = _cad_doc
                _want_bc = node.get("body_count")
                if isinstance(_want_bc, int) and _want_bc >= 1:
                    _bodies_resp = port.execute("analyze_model", {"analysis_type": "bodies"}, sv)
                    _b_feats = ((_bodies_resp.get("cadState") or {}).get("features")) or []
                    if _b_feats and isinstance(_b_feats[0], str):
                        try:
                            _b_obj = json.loads(_b_feats[0])
                            _got_bc = _b_obj.get("body_count")
                            if isinstance(_got_bc, int) and _got_bc != _want_bc:
                                raise ValueError(f"base_brep body_count mismatch: expected {_want_bc}, got {_got_bc}")
                        except json.JSONDecodeError:
                            pass
                rec["status"] = "COMPLETED"
                rec["feature_name"] = _cad_doc or os.path.basename(_step_abs)
                rec["step_sha256"] = _actual_sha
                rec["elapsed_s"] = round(time.monotonic() - t_node_start, 3)
                rec["ops"] = [{"tool": "open_document", "file_path": _step_abs, "state_version": sv}]
                if nid:
                    node_features[nid] = rec["feature_name"]
                result.node_log.append(rec)
                result.nodes_completed += 1
                continue
            if ntype == "component" and (node.get("subassembly_graph") is not None or node.get("subassembly_artifact") is not None):
                resolved_subasm_path, sv, sub_calls = _build_subassembly(
                    port, node, sv, subassembly_cache, _depth, require_sketch_frame, rec
                )
                result.exec_calls += sub_calls
            elif (
                ntype == "component"
                and isinstance(node.get("source"), dict)
                and isinstance(node["source"].get("doc_key"), str)
                and node["source"]["doc_key"].strip()
            ):
                resolved_subasm_path, sv, dk_calls = _build_doc_key_component(
                    port, node, node["source"]["doc_key"].strip(), doc_registry, sv,
                    subassembly_cache, doc_key_map, visiting_doc_keys, _depth, require_sketch_frame, rec
                )
                result.exec_calls += dk_calls
            elif (
                ntype == "component"
                and isinstance(node.get("source"), dict)
                and isinstance(node["source"].get("path"), str)
                and node["source"]["path"].strip().lower().endswith(".json")
            ):
                resolved_subasm_path, sv, part_calls = _build_ir_component(
                    port, node, node["source"]["path"].strip(), sv, subassembly_cache, _depth, require_sketch_frame, rec
                )
                result.exec_calls += part_calls
            if isinstance(rec.get("_child_features"), dict):
                nested_child_features[nid] = rec.pop("_child_features")
            upcoming_fillet_targets = []
            if ntype == "fillet":
                for fn in nodes[idx_node + 1:]:
                    if not isinstance(fn, dict) or fn.get("type") != "fillet":
                        continue
                    if fn.get("mode") in ("full_round", "face"):
                        continue
                    for fe in (fn.get("edges") or []):
                        if isinstance(fe, dict) and isinstance(fe.get("near"), list) and len(fe["near"]) >= 3:
                            upcoming_fillet_targets.append({
                                "id": fn.get("id"),
                                "near": [float(fe["near"][0]), float(fe["near"][1]), float(fe["near"][2])],
                            })
                            if len(upcoming_fillet_targets) >= 250:
                                break
                    if len(upcoming_fillet_targets) >= 250:
                        break
            ops = _plan_node(port, node, sv, node_features, rec,
                             component_entity_cache=component_entity_cache,
                             node_defs=node_defs,
                             resolved_subasm_path=resolved_subasm_path,
                             prefer_plane=bool(graph.get("prefer_plane")),
                             direct_edge_coords=bool(graph.get("direct_edge_coords")),
                             auto_dimension_sketches=bool(graph.get("auto_dimension_sketches")),
                             fully_define_sketches=bool(graph.get("fully_define_sketches")),
                             disable_sketch_batch=(nid in curve_path_sketches),
                             graph_schema_version=graph.get("schema_version"),
                             fillet_policy=graph_fillet_policy,
                             watch_targets=upcoming_fillet_targets or None,
                             nested_child_features=nested_child_features)  # may do a live (read-only) resolve
            if defer_mate_rebuild and ntype == "mate" and idx_node != last_mate_idx and "rebuild" not in node:
                for _op in ops:
                    if _op.tool == "add_mate":
                        _op.params["rebuild"] = False
            if node is nodes[-1] and ntype == "sketch":
                # Only a TRAILING standalone sketch needs an explicit close. Intermediate sketches
                # stay active for their consuming feature, and loft profiles retain historical behavior.
                ops = list(ops) + [lowering.Op("exit_sketch", {}, "close trailing sketch and rebuild")]
            last_resp = None
            frame_fn = None  # 2D coord transform for this node's entities (sketch frame fix)
            frame_mirror = False
            last_created_sketch = None
            attach_point_name = None
            created_sketches = []
            ef_sketches = []  # v0.28.0: tracks generated edge_flange_sketch names for multi-edge custom profiles
            ef_prof_idx = 0
            ef_cur_edge_idx = None
            node_saved_subs = resume_completed_sub_ops if (resume_pending_node and nid == resume_pending_node) else {}
            if resume_pending_node and nid == resume_pending_node:
                resume_pending_node = None
                resume_completed_sub_ops = {}
            node_completed_sub_ops = []
            if node_saved_subs and ntype == "sketch":
                # If a sketch node resumed mid-way after create_sketch completed, verify active sketch matches.
                first_sub = node_saved_subs.get(0)
                expected_sk = ((first_sub.get("cadState") or {}).get("activeSketch")) if isinstance(first_sub, dict) else None
                if expected_sk and resume_active_sketch and _norm_doc_title(expected_sk) != _norm_doc_title(resume_active_sketch):
                    raise FeatureError(
                        "active sketch '%s' does not match checkpointed sketch '%s'" % (resume_active_sketch, expected_sk),
                        code="RESUME_UNSAFE", node_id=nid, node_type=ntype, step="resume_sketch",
                    )
                if expected_sk and not resume_active_sketch and len(node_saved_subs) < len(ops):
                    raise FeatureError(
                        "checkpointed sketch '%s' is no longer open; cannot safely continue mid-sketch" % expected_sk,
                        code="RESUME_UNSAFE", node_id=nid, node_type=ntype, step="resume_sketch",
                    )
            for op_idx, op in enumerate(ops):
                params = _fill_placeholders(
                    op, last_resp, node_features, nid, ntype,
                    last_created_sketch=last_created_sketch, created_sketches=created_sketches,
                    attach_point_name=attach_point_name,
                )
                if (
                    ntype == "edge_flange"
                    and op.tool == "sheet_metal_feature"
                    and isinstance(node.get("profiles"), list)
                    and isinstance(node.get("edges"), list)
                    and ef_prof_idx >= 1
                ):
                    if params.get("feature_type") == "edge_flange_sketch" and "ex" in params and ef_prof_idx < len(node["edges"]):
                        _ef_idxs, _ = resolve_edges_by_anchor(port, sv, [node["edges"][ef_prof_idx]], node_id=nid)
                        ef_cur_edge_idx = int(_ef_idxs[0])
                        params = {k: v for k, v in params.items() if k not in ("ex", "ey", "ez")}
                        params["edge_index"] = ef_cur_edge_idx
                    elif params.get("feature_type") == "edge_flange_finish" and "ex" in params and ef_cur_edge_idx is not None:
                        params = {k: v for k, v in params.items() if k not in ("ex", "ey", "ez")}
                        params["edge_index"] = ef_cur_edge_idx
                        ef_cur_edge_idx = None
                if (
                    ntype == "edge_flange"
                    and op.tool == "sheet_metal_feature"
                    and params.get("feature_type") == "edge_flange_finish"
                    and isinstance(params.get("sketch_names"), str)
                    and "<<EF_SKETCH_" in params["sketch_names"]
                ):
                    s_raw = params["sketch_names"]
                    for si, snm in enumerate(ef_sketches):
                        s_raw = s_raw.replace("<<EF_SKETCH_%d>>" % si, snm)
                    params = dict(params)
                    params["sketch_names"] = s_raw
                if frame_fn is not None and op.tool == "add_sketch_entity":
                    params = _transform_entity_params(params, frame_fn, frame_mirror)
                elif frame_fn is not None and op.tool == "add_sketch_entities" and isinstance(params.get("segments"), list):
                    params = dict(params)
                    params["segments"] = [
                        _transform_entity_params(seg, frame_fn, frame_mirror)
                        for seg in params["segments"]
                    ]
                elif frame_fn is not None and op.tool == "add_sketch_constraint":
                    _changed_c = False
                    _cp = dict(params)
                    if isinstance(_cp.get("px1"), (int, float)) and isinstance(_cp.get("py1"), (int, float)):
                        _cp["px1"], _cp["py1"] = frame_fn(float(_cp["px1"]), float(_cp["py1"]))
                        _changed_c = True
                    if isinstance(_cp.get("px2"), (int, float)) and isinstance(_cp.get("py2"), (int, float)):
                        _cp["px2"], _cp["py2"] = frame_fn(float(_cp["px2"]), float(_cp["py2"]))
                        _changed_c = True
                    if _changed_c:
                        params = _cp
                elif frame_fn is not None and op.tool == "add_dimension":
                    if isinstance(params.get("px"), (int, float)) and isinstance(params.get("py"), (int, float)):
                        params = dict(params)
                        params["px"], params["py"] = frame_fn(float(params["px"]), float(params["py"]))
                # v0.9.16 (P8): Transform revolve axis coords through the preceding sketch's frame transform
                # so custom-frame sketches (e.g. Right Plane custom xdir/ydir) match their transformed lines.
                if (
                    ntype == "revolve"
                    and op.tool == "extrude_feature"
                    and sketch_frame_fns.get(node.get("sketch")) is not None
                    and all(k in params for k in ("axis_x1", "axis_y1", "axis_x2", "axis_y2"))
                ):
                    sk_fn = sketch_frame_fns[node.get("sketch")]
                    nx1, ny1 = sk_fn(float(params["axis_x1"]), float(params["axis_y1"]))
                    nx2, ny2 = sk_fn(float(params["axis_x2"]), float(params["axis_y2"]))
                    params = dict(params)
                    params["axis_x1"], params["axis_y1"] = nx1, ny1
                    params["axis_x2"], params["axis_y2"] = nx2, ny2
                # PR #4: Transform extrude region_anchors (interior_point/point_2d & exclude_points/excluded_regions)
                # through the sketch's frame transform so rotated/translated/flipped frames match SW local coords.
                if (
                    ntype == "extrude"
                    and op.tool == "extrude_feature"
                    and isinstance(params.get("region_indices"), str)
                    and params["region_indices"].lstrip().startswith("[")
                ):
                    try:
                        _parsed_ra = json.loads(params["region_indices"])
                    except Exception:
                        _parsed_ra = None
                    if isinstance(_parsed_ra, list) and _parsed_ra and all(isinstance(a, dict) for a in _parsed_ra):
                        _sk_id = node.get("sketch")
                        _default_fn = sketch_frame_fns.get(_sk_id)
                        _meas_frame = sketch_measured_frames.get(_sk_id)
                        _new_ra = []
                        for _a in _parsed_ra:
                            _a2 = dict(_a)
                            _tf_fn = _default_fn
                            if isinstance(_a2.get("sketch_frame"), dict) and isinstance(_meas_frame, dict):
                                _tf_fn, _ = _sketch_frame_transform(_a2["sketch_frame"], _meas_frame)
                            _ip_raw = _a2.get("interior_point") if _a2.get("interior_point") is not None else _a2.get("point_2d")
                            if isinstance(_ip_raw, list) and len(_ip_raw) == 2:
                                _src_ip = [float(_ip_raw[0]), float(_ip_raw[1])]
                                _a2["source_interior_point"] = _src_ip
                                if _tf_fn is not None:
                                    _nu, _nv = _tf_fn(_src_ip[0], _src_ip[1])
                                    _a2["interior_point"] = [_nu, _nv]
                                else:
                                    _a2["interior_point"] = _src_ip
                            _ex_src = []
                            for _epk in ("exclude_points", "excluded_points"):
                                if isinstance(_a2.get(_epk), list):
                                    for _ep in _a2[_epk]:
                                        if isinstance(_ep, list) and len(_ep) == 2:
                                            _ex_src.append([float(_ep[0]), float(_ep[1])])
                            if not _ex_src and isinstance(_a2.get("excluded_regions"), list):
                                for _er in _a2["excluded_regions"]:
                                    if isinstance(_er, dict):
                                        _ep = _er.get("point_2d") if _er.get("point_2d") is not None else _er.get("interior_point")
                                        if isinstance(_ep, list) and len(_ep) == 2:
                                            _ex_src.append([float(_ep[0]), float(_ep[1])])
                                    elif isinstance(_er, list) and len(_er) == 2:
                                        _ex_src.append([float(_er[0]), float(_er[1])])
                            if _ex_src:
                                _a2["source_exclude_points"] = _ex_src
                                if _tf_fn is not None:
                                    _a2["exclude_points"] = [list(_tf_fn(_p[0], _p[1])) for _p in _ex_src]
                                else:
                                    _a2["exclude_points"] = _ex_src
                            _new_ra.append(_a2)
                        params = dict(params)
                        params["region_indices"] = json.dumps(_new_ra)
                # Task 03 diagnostics: direction conflict, overlapping contours, missing explicit reversed.
                if ntype == "extrude" and op.tool == "extrude_feature":
                    _sk_def = node_defs.get(node.get("sketch")) if isinstance(node_defs, dict) else None
                    _prof = (_sk_def.get("profile") or []) if isinstance(_sk_def, dict) else []
                    _end_k = node.get("end", "blind")
                    if _end_k in ("mid_plane", "through_all_both") and node.get("reversed") is not None:
                        _cw = (
                            "DIRECTION_CONFLICT_IGNORED: node %s specifies reversed=%s with bidirectional "
                            "end='%s'; 'reversed' is ignored." % (nid, node.get("reversed"), _end_k)
                        )
                        rec.setdefault("warnings", []).append(_cw)
                        result.warnings.append(_cw)
                    _wdir = node.get("world_direction")
                    if isinstance(_wdir, list) and len(_wdir) == 3 and isinstance(_sk_def, dict):
                        _sfr = _sk_def.get("frame") or ((_sk_def.get("ref") or {}).get("frame") if isinstance(_sk_def.get("ref"), dict) else None)
                        if isinstance(_sfr, dict) and isinstance(_sfr.get("xdir"), list) and isinstance(_sfr.get("ydir"), list):
                            _xd, _yd = _sfr["xdir"], _sfr["ydir"]
                            _nir = [
                                _xd[1] * _yd[2] - _xd[2] * _yd[1],
                                _xd[2] * _yd[0] - _xd[0] * _yd[2],
                                _xd[0] * _yd[1] - _xd[1] * _yd[0],
                            ]
                            if node.get("reversed") is True:
                                _nir = [-_nir[0], -_nir[1], -_nir[2]]
                            _nlen = math.sqrt(sum(c * c for c in _nir)) or 1.0
                            _wlen = math.sqrt(sum(float(c) * float(c) for c in _wdir)) or 1.0
                            _dot_w = sum((_nir[k] / _nlen) * (float(_wdir[k]) / _wlen) for k in range(3))
                            if _dot_w < -0.5:
                                raise FeatureError(
                                    "extrude direction conflicts with declared world_direction (dot=%.3f)" % _dot_w,
                                    code="EXTRUDE_DIRECTION_CONFLICT", node_id=nid, node_type=ntype, step="check_direction",
                                )
                    _overlaps = _detect_overlapping_sketch_contours(_prof)
                    if _overlaps and not node.get("region_anchors") and not node.get("region_indices"):
                        rec["overlapping_contours_detected"] = {
                            "overlap_pairs": len(_overlaps),
                            "handled": True,
                            "severity": "info",
                        }
                        _ow = (
                            "OVERLAPPING_CONTOURS_EVEN_ODD_ADVISORY: node %s sketch '%s' has %d overlapping "
                            "closed contour pair(s) without explicit region_anchors/region_indices "
                            "(handled=true, using default even-odd region)."
                            % (nid, node.get("sketch"), len(_overlaps))
                        )
                        rec_warns = rec.setdefault("warnings", [])
                        if _ow not in rec_warns:
                            rec_warns.append(_ow)
                        if _ow not in result.warnings:
                            result.warnings.append(_ow)
                    if (
                        (graph.get("schema_version") == "crosscad-ir/1.0" or use_ir_normal)
                        and _end_k in ("blind", "through_all", "up_to_next")
                        and node.get("reversed") is None
                    ):
                        rec["direction_diagnostic"] = "MISSING_EXPLICIT_REVERSED_DEFAULTED_PLUS_NORMAL"
                        missing_dir_nodes.append(str(nid))
                # Task 03 diagnostic: single-sided through_all cut/boss on multi-contour sketch without explicit region or reversed.
                if (
                    ntype == "extrude"
                    and op.tool == "extrude_feature"
                    and node.get("end") == "through_all"
                    and "reversed" not in node
                    and not node.get("region_anchors")
                    and not node.get("region_indices")
                ):
                    _sk_def = node_defs.get(node.get("sketch")) if isinstance(node_defs, dict) else None
                    _prof = (_sk_def.get("profile") or []) if isinstance(_sk_def, dict) else []
                    _closed_prims = sum(1 for pr in _prof if isinstance(pr, dict) and pr.get("kind") in ("circle", "rectangle", "ellipse", "slot", "slot_arc"))
                    _line_prims = sum(1 for pr in _prof if isinstance(pr, dict) and pr.get("kind") in ("line", "arc", "arc_3point", "spline"))
                    if _closed_prims >= 2 or (_closed_prims >= 1 and _line_prims >= 2):
                        _dw = (
                            "SINGLE_SIDED_THROUGH_ALL_MULTI_CONTOUR_ADVISORY: node %s uses single-sided "
                            "end='through_all' without explicit 'reversed' on a multi-contour sketch '%s'; "
                            "verify whether end='through_all_both' or explicit region_anchors is intended."
                            % (nid, node.get("sketch"))
                        )
                        rec.setdefault("warnings", []).append(_dw)
                        result.warnings.append(_dw)
                # SW-03: Resolve extrude direction via extrude_direction_basis ('sketch_frame' vs 'canonical_datum').
                # - 'sketch_frame': align desired world direction (+/- n_declared) against create_sketch's measured
                #   normal n_measured so zero-offset flipped frames (e.g. Creo F1/F2) extrude in the declared direction.
                # - 'canonical_datum': preserve historical v0.8.3/v0.8.5 behavior verbatim (Wheel n8/n10 zero regression).
                # Compensate once, even when both legacy and IR options are set.
                if (
                    ntype == "extrude"
                    and op.tool == "extrude_feature"
                    and node.get("end", "blind") not in ("mid_plane", "through_all_both")
                ):
                    if extrude_basis == "sketch_frame":
                        if bool(graph.get("auto_generated")) or bool(graph.get("compensate_flipped_face_normal")):
                            rec.setdefault("warnings", []).append(
                                "extrude_direction_basis='sketch_frame' takes precedence over "
                                "auto_generated/compensate_flipped_face_normal"
                            )
                        sk_id = node.get("sketch")
                        n_decl = sketch_declared_normals.get(sk_id)
                        n_meas = sketch_measured_normals.get(sk_id)
                        if n_decl is not None and n_meas is not None:
                            reversed_flag = bool(node.get("reversed", False))
                            desired_dir = [-c for c in n_decl] if reversed_flag else list(n_decl)
                            dot_dn = (
                                desired_dir[0] * n_meas[0]
                                + desired_dir[1] * n_meas[1]
                                + desired_dir[2] * n_meas[2]
                            )
                            if abs(dot_dn) < 0.9:
                                rec.setdefault("warnings", []).append(
                                    "SKETCH_FRAME_NORMAL_NON_COLLINEAR: dot=%.6f between declared "
                                    "and measured sketch normals" % dot_dn
                                )
                            effective_reverse = (dot_dn < 0.0)
                            params = dict(params)
                            params["reverse"] = effective_reverse
                            rec["extrude_direction_resolution"] = {
                                "basis": "sketch_frame",
                                "input_reversed": reversed_flag,
                                "effective_reverse": effective_reverse,
                                "dot": round(dot_dn, 6),
                            }
                            if effective_reverse != reversed_flag:
                                rec["extrude_direction_compensated"] = "SKETCH_FRAME_BASIS_ALIGNED"
                        else:
                            rec.setdefault("warnings", []).append(
                                "SKETCH_FRAME_BASIS_UNAVAILABLE: missing declared or measured sketch "
                                "normal for '%s'" % sk_id
                            )
                    elif sketch_normal_flipped.get(node.get("sketch")) is True:
                        if use_ir_normal or bool(graph.get("auto_generated")) or bool(graph.get("compensate_flipped_face_normal")):
                            params = dict(params)
                            params["reverse"] = not bool(params.get("reverse"))
                            rec["extrude_direction_compensated"] = "FLIPPED_FACE_NORMAL"
                        else:
                            warn = (
                                f"INFO: node {nid}: sketch '{node.get('sketch')}' landed on a face whose normal is "
                                "anti-parallel to the canonical datum normal; keeping explicit 'reversed' verbatim "
                                "(recommended: set extrude_direction_basis='sketch_frame' in IR, or pass "
                                "graph.auto_generated=true / compensate_flipped_face_normal=true to auto-flip)."
                            )
                            rec.setdefault("warnings", []).append(warn)
                def _persist_pending(op_id_val, _op_idx=op_idx, _op_tool=op.tool):
                    if ckpt_file and not _op_tool.startswith("analyze_"):
                        try:
                            _save_checkpoint(ckpt_file, _build_checkpoint_payload(
                                graph_sha=graph_sha,
                                active_document=result.active_document,
                                server_instance=server_instance,
                                completed_nodes=result.nodes_completed,
                                nodes_total=result.nodes_total,
                                last_completed_id=last_completed_id,
                                node_features=node_features,
                                state_version=sv,
                                sketch_frames=sketch_frames_meta,
                                fillet_feature_to_node=fillet_feature_to_node,
                                node_types=node_types,
                                pending_node=nid,
                                pending_op_index=_op_idx,
                                pending_tool=_op_tool,
                                operation_id=op_id_val,
                                completed_sub_ops=node_completed_sub_ops,
                            ))
                        except OSError as ck_ex:
                            result.warnings.append("checkpoint pre-write warning: %s" % ck_ex)

                def _exec_op(tool_name, tool_params, cur_sv):
                    if ckpt_file and hasattr(port, "execute_with_id") and getattr(port, "supports_live_reconcile", False):
                        return port.execute_with_id(tool_name, tool_params, cur_sv, on_op_id=_persist_pending)
                    return port.execute(tool_name, tool_params, cur_sv)

                if op_idx in node_saved_subs:
                    resp = node_saved_subs[op_idx]
                    rec["recovered_sub_ops"] = rec.get("recovered_sub_ops", 0) + 1
                    new_sv = resp.get("stateVersion")
                    if isinstance(new_sv, int) and new_sv > sv:
                        sv = new_sv
                    last_resp = resp
                elif op.tool == "add_sketch_entities" and isinstance(params.get("segments"), list):
                    resp = _exec_op(op.tool, params, sv)
                    result.exec_calls += 1
                    if resp.get("status") != "COMPLETED":
                        # S7 fallback: if batch failed (bad segment or mock port without batch support),
                        # replay segments individually so the exact failing segment is diagnosed.
                        for seg_idx, seg_params in enumerate(params["segments"]):
                            seg_op = lowering.Op("add_sketch_entity", seg_params, "fallback segment #%d" % seg_idx)
                            resp = _exec_op("add_sketch_entity", seg_params, sv)
                            result.exec_calls += 1
                            sv = _advance(resp, sv, nid, ntype, seg_op)
                            last_resp = resp
                    else:
                        sv = _advance(resp, sv, nid, ntype, op)
                        last_resp = resp
                else:
                    resp = _exec_op(op.tool, params, sv)
                    result.exec_calls += 1
                    sv = _advance(resp, sv, nid, ntype, op)
                    last_resp = resp
                if isinstance(resp, dict) and resp.get("server_instance"):
                    server_instance = resp["server_instance"]
                if ckpt_file and not op.tool.startswith("analyze_") and isinstance(resp, dict) and resp.get("status") in ("COMPLETED", "DUPLICATE"):
                    node_completed_sub_ops.append({"op_index": op_idx, "tool": op.tool, "receipt": resp})
                cad_state = resp.get("cadState") or {}
                if cad_state.get("activeDocument"):
                    result.active_document = cad_state["activeDocument"]
                feats = cad_state.get("features") or []
                _cur_vol = ((resp.get("result_geometry") or {}).get("volume")) if isinstance(resp, dict) else None
                if isinstance(_cur_vol, (int, float)):
                    if (
                        ntype == "extrude"
                        and op.tool == "extrude_feature"
                        and node.get("operation") == "cut"
                        and resp.get("status") == "COMPLETED"
                        and prev_solid_volume is not None
                        and abs(float(_cur_vol) - float(prev_solid_volume)) <= 1e-12
                    ):
                        _zw = "ZERO_VOLUME_CHANGE_CUT_WARNING: node %s (cut) produced zero volume change (V=%s)." % (nid, _cur_vol)
                        rec.setdefault("warnings", []).append(_zw)
                        result.warnings.append(_zw)
                    prev_solid_volume = float(_cur_vol)
                if (
                    ntype == "extrude"
                    and op.tool == "extrude_feature"
                    and isinstance(resp, dict)
                    and resp.get("status") == "COMPLETED"
                    and (isinstance(node.get("region_anchors"), list) or isinstance(node.get("region_indices"), list))
                ):
                    _req_regs = node.get("region_anchors") if isinstance(node.get("region_anchors"), list) else node.get("region_indices")
                    _expected_rc = len(_req_regs)
                    _sel_rc = (resp.get("result_geometry") or {}).get("selected_region_count")
                    rec["region_selection_verified"] = {"requested": _expected_rc, "selected": _sel_rc}
                    if isinstance(_sel_rc, int) and _sel_rc != _expected_rc:
                        raise FeatureError(
                            "requested %d sketch region(s) but SolidWorks selected %d" % (_expected_rc, _sel_rc),
                            code="REGION_SELECTION_MISMATCH", node_id=nid, node_type=ntype, step="extrude_feature",
                        )
                if op.tool == "add_reference_geometry" and (op.params or {}).get("type") == "point" and feats and feats[0]:
                    attach_point_name = feats[0]
                if nid and feats and feats[0] and op.tool not in ("add_sketch_entity", "add_sketch_entities", "add_3d_sketch_entity", "add_sketch_constraint", "add_dimension"):
                    node_features[nid] = feats[0]
                    if ntype == "fillet" and op.tool == "add_edge_feature":
                        fillet_feature_to_node[feats[0]] = nid
                if ntype == "fillet" and op.tool == "add_edge_feature" and isinstance(resp, dict):
                    _rg = resp.get("result_geometry") or {}
                    if isinstance(_rg.get("fillet_audit"), dict):
                        rec["fillet_audit"] = _rg["fillet_audit"]
                    if _rg.get("fillet_outcome") == "COVERED_BY_PRIOR_FILLET":
                        _covering = list(_rg.get("covering_features") or [])
                        _abs_cf = next((cf for cf in _covering if cf in fillet_feature_to_node), None)
                        if _abs_cf is not None:
                            rec["fillet_outcome"] = "ABSORBED"
                            rec["absorbed_by"] = fillet_feature_to_node[_abs_cf]
                            rec["absorbed_by_feature"] = _abs_cf
                            _fw = "node %s (fillet): ABSORBED by %s (%s) with geometric coverage evidence" % (
                                nid, fillet_feature_to_node[_abs_cf], _abs_cf
                            )
                        else:
                            rec["fillet_outcome"] = "ALREADY_APPLIED"
                            rec["covering_features"] = _covering
                            _fw = "node %s (fillet): ALREADY_APPLIED by existing fillet feature(s) %s" % (
                                nid, _covering
                            )
                        rec.setdefault("warnings", []).append(_fw)
                        result.warnings.append(_fw)
                    else:
                        if _rg.get("fillet_execution_mode"):
                            rec["fillet_execution_mode"] = _rg["fillet_execution_mode"]
                            if _rg["fillet_execution_mode"] == "FALLBACK_NO_PROPAGATE":
                                _fw = "node %s (fillet): FALLBACK_NO_PROPAGATE succeeded after propagate_tangent=true returned null" % nid
                                rec.setdefault("warnings", []).append(_fw)
                                result.warnings.append(_fw)
                        if _rg.get("propagation_clamped_reason"):
                            rec["propagation_clamped_reason"] = _rg["propagation_clamped_reason"]
                            _fw = "node %s (fillet): propagation clamped (%s)" % (nid, _rg["propagation_clamped_reason"])
                            rec.setdefault("warnings", []).append(_fw)
                            result.warnings.append(_fw)
                if op.tool in ("create_sketch", "create_3d_sketch"):
                    # A sketch's runtime NAME (renumbered/localized on the rebuild) lives in
                    # cadState.activeSketch, not features — record it so a later loft/sweep can
                    # reference this sketch node BY NAME (like circular_pattern's seed).
                    ask = (resp.get("cadState") or {}).get("activeSketch")
                    if nid and ask:
                        node_features[nid] = ask
                src_frame = node.get("frame") or (
                    node["ref"].get("frame") if isinstance(node.get("ref"), dict) else None
                )
                if _echoes_frame(op) and ntype == "sketch":
                    _ref_obj = node.get("ref") if isinstance(node.get("ref"), dict) else {}
                    _dk = _ref_obj.get("datum")
                    _meas = ((resp.get("result_geometry") or {}).get("frame"))
                    _src_fr = node.get("frame") or _ref_obj.get("frame")
                    _n_decl = _unit_normal_from_frame(_src_fr)
                    if nid and _n_decl is not None:
                        sketch_declared_normals[nid] = _n_decl
                    _n_meas = _unit_normal_from_frame(_meas)
                    if nid and _n_meas is not None:
                        sketch_measured_normals[nid] = _n_meas
                    if (
                        not (use_ir_normal and src_frame)
                        and nid
                        and _dk in _CANONICAL_DATUM_BASIS
                        and _n_meas is not None
                    ):
                        _cn = _CANONICAL_DATUM_BASIS[_dk][2]
                        if (_n_meas[0] * _cn[0] + _n_meas[1] * _cn[1] + _n_meas[2] * _cn[2]) < -0.9:
                            sketch_normal_flipped[nid] = True
                            rec["sketch_normal_flipped"] = True
                            sketch_frames_meta.setdefault(nid, {})["flipped"] = True
                if op.tool in ("create_sketch", "create_3d_sketch"):
                    _sk_nm = ((resp.get("cadState") or {}).get("activeSketch"))
                    if _sk_nm:
                        last_created_sketch = _sk_nm
                        created_sketches.append(_sk_nm)
                src_frame = node.get("frame") or (
                    node["ref"].get("frame") if isinstance(node.get("ref"), dict) else None
                )
                if ntype == "edge_flange" and _echoes_frame(op) and isinstance(node.get("profiles"), list):
                    _ef_sk = ((resp.get("cadState") or {}).get("activeSketch"))
                    if _ef_sk:
                        ef_sketches.append(_ef_sk)
                    if ef_prof_idx < len(node["profiles"]) and isinstance(node["profiles"][ef_prof_idx], dict):
                        src_frame = node["profiles"][ef_prof_idx].get("frame")
                    ef_prof_idx += 1
                if _echoes_frame(op) and src_frame:
                    # The node records the ORIGINAL sketch's frame; the response carries the
                    # frame the op just MEASURED (create_sketch — or edge_flange_sketch, whose
                    # generated profile sketch has an UNPREDICTABLE frame). Coordinates are
                    # transformed between them — correctness never depends on the support
                    # (face/plane/normal sign) or on how the API oriented the generated sketch.
                    # NOTE: the wire key is snake_case "result_geometry" (ADR-023's explicit
                    # JsonProperty), unlike the camelCase rest of the response.
                    measured = ((resp.get("result_geometry") or {}).get("frame"))
                    if not measured:
                        raise FeatureError(
                            "the node declares a sketch frame but the sketch-creating op "
                            "echoed none (execution layer too old?)",
                            code="FRAME_UNAVAILABLE", node_id=nid, node_type=ntype,
                            step=op.tool)
                    frame_fn, frame_mirror = _sketch_frame_transform(src_frame, measured)
                    if nid and ntype == "sketch" and isinstance(measured, dict):
                        sketch_measured_frames[nid] = measured
                    # det of the in-plane transform equals (Xd x Yd) dot (Xm x Ym).
                    if use_ir_normal and nid and ntype == "sketch" and frame_mirror:
                        sketch_normal_flipped[nid] = True
                        rec["sketch_normal_flipped"] = True
                    if nid and ntype == "sketch" and frame_fn is not None:
                        sketch_frame_fns[nid] = frame_fn
                        sketch_frames_meta[nid] = {
                            "ref_frame": src_frame,
                            "measured_frame": measured,
                            "flipped": bool(sketch_normal_flipped.get(nid)),
                        }
                elif _echoes_frame(op) and ntype == "sketch" and not src_frame:
                    ref_obj = node.get("ref") if isinstance(node.get("ref"), dict) else {}
                    if ref_obj.get("offset") or ref_obj.get("face"):
                        measured = ((resp.get("result_geometry") or {}).get("frame"))
                        datum_key = ref_obj.get("datum")
                        auto_compensated = False
                        if (
                            isinstance(measured, dict)
                            and isinstance(measured.get("origin"), list)
                            and isinstance(measured.get("xdir"), list)
                            and isinstance(measured.get("ydir"), list)
                            and not ref_obj.get("face")
                            and datum_key in _CANONICAL_DATUM_BASIS
                            and ref_obj.get("offset")
                        ):
                            canon_frame = _canonical_datum_frame(datum_key, float(ref_obj["offset"]))
                            fn, mir = _sketch_frame_transform(canon_frame, measured)
                            if fn is not None:
                                frame_fn, frame_mirror = fn, mir
                                if nid:
                                    sketch_frame_fns[nid] = fn
                                    sketch_frames_meta[nid] = {
                                        "ref_frame": canon_frame,
                                        "measured_frame": measured,
                                        "flipped": bool(sketch_normal_flipped.get(nid)),
                                    }
                                auto_compensated = True
                                rec["frame_compensation"] = {
                                    "code": "SKETCH_AXIS_FLIPPED_COMPENSATED",
                                    "datum": datum_key,
                                    "offset": float(ref_obj["offset"]),
                                    "canonical_frame": canon_frame,
                                    "measured_frame": measured,
                                    "mirrored": mir,
                                }
                                warn = (
                                    f"node {nid}: sketch on offset datum '{datum_key}' omitted 'frame' and "
                                    f"measured_frame differed from canonical '{datum_key}'; auto-compensated 2D coords "
                                    f"(mirrored={str(mir).lower()}) | code=SKETCH_AXIS_FLIPPED_COMPENSATED | "
                                    f"measured_frame={json.dumps(measured, separators=(',', ':'))}"
                                    f"{' (axis_flipped=true!)' if mir else ''}"
                                )
                                result.warnings.append(warn)
                                rec.setdefault("warnings", []).append(warn)
                        if not auto_compensated:
                            frame_note = ""
                            flipped = False
                            if isinstance(measured, dict):
                                xd = measured.get("xdir")
                                yd = measured.get("ydir")
                                flipped = (
                                    (isinstance(xd, list) and len(xd) >= 3 and min(xd) < -0.5)
                                    or (isinstance(yd, list) and len(yd) >= 3 and min(yd) < -0.5)
                                )
                                frame_note = " | measured_frame=%s%s" % (
                                    json.dumps(measured, separators=(",", ":")),
                                    " (axis_flipped=true!)" if flipped else "",
                                )
                                if flipped:
                                    rec["frame_warning"] = {
                                        "code": "SKETCH_AXIS_FLIPPED",
                                        "measured_frame": measured,
                                    }
                            if flipped or graph.get("source_mode") != "forward":
                                warn = (
                                    f"node {nid}: sketch on offset/face omitted 'frame'; 2D coords used verbatim"
                                    f"{frame_note} "
                                    "(pass frame from analyze_model(sketch).plane.frame for reverse reconstruction)"
                                )
                                result.warnings.append(warn)
                                rec.setdefault("warnings", []).append(warn)
                            else:
                                rec["frame_info"] = measured
                # v0.13.2: Propagate sketch_status / is_fully_defined from fully_define / auto_dimension
                # so submit_feature_graph never silently hides an under_defined sketch in fully_defined mode.
                if op.tool == "add_sketch_constraint" and (op.params or {}).get("constraint_type") in ("fully_define", "auto_dimension", "apply_sketch_intent"):
                    f_list = ((resp.get("cadState") or {}).get("features")) or []
                    for item in f_list:
                        if not isinstance(item, str):
                            continue
                        if item.startswith("sketch_status="):
                            rec["sketch_status"] = item.split("=", 1)[1]
                        elif item.startswith("is_fully_defined="):
                            rec["is_fully_defined"] = (item.split("=", 1)[1].lower() == "true")
                        elif item.startswith("design_intent_metrics="):
                            try:
                                sk_m = json.loads(item.split("=", 1)[1])
                                if isinstance(sk_m, dict):
                                    rec["design_intent_metrics"] = sk_m
                                    agg = result.design_intent_metrics
                                    if agg is None:
                                        agg = {
                                            "sketches_with_intent": 0,
                                            "fully_defined_sketches": 0,
                                            "constraints_attempted": 0,
                                            "constraints_retained": 0,
                                            "constraints_rolled_back": 0,
                                            "dimensions_attempted": 0,
                                            "dimensions_retained": 0,
                                            "dimensions_rolled_back": 0,
                                            "auxiliary_added": 0,
                                        }
                                        result.design_intent_metrics = agg
                                    agg["sketches_with_intent"] += 1
                                    if sk_m.get("is_fully_defined") is True:
                                        agg["fully_defined_sketches"] += 1
                                    for mk in (
                                        "constraints_attempted",
                                        "constraints_retained",
                                        "constraints_rolled_back",
                                        "dimensions_attempted",
                                        "dimensions_retained",
                                        "dimensions_rolled_back",
                                        "auxiliary_added",
                                    ):
                                        agg[mk] += int(sk_m.get(mk) or 0)
                            except Exception:
                                pass
                        elif item.startswith("WARNING="):
                            warn_msg = f"node {nid}: {item}"
                            result.warnings.append(warn_msg)
                            rec.setdefault("warnings", []).append(warn_msg)
                rec["ops"].append({"tool": op.tool, "note": op.note, "state_version": sv})
            if nid and nid in node_features:
                rec["feature_name"] = node_features[nid]
            rec["elapsed_s"] = round(time.monotonic() - t_node_start, 3)
            if rec.get("fillet_outcome") in ("ABSORBED", "ALREADY_APPLIED"):
                rec["status"] = rec["fillet_outcome"]
            else:
                rec["status"] = "COMPLETED_RECOVERED" if rec.get("recovered_sub_ops") else "COMPLETED"
            _bubble_node_warnings(result, nid, rec)
            result.node_log.append(rec)
            result.nodes_completed += 1
            last_completed_id = nid
            if ckpt_file:
                try:
                    _save_checkpoint(ckpt_file, _build_checkpoint_payload(
                        graph_sha=graph_sha,
                        active_document=result.active_document,
                        server_instance=server_instance,
                        completed_nodes=result.nodes_completed,
                        nodes_total=result.nodes_total,
                        last_completed_id=last_completed_id,
                        node_features=node_features,
                        state_version=sv,
                        sketch_frames=sketch_frames_meta,
                        fillet_feature_to_node=fillet_feature_to_node,
                        node_types=node_types,
                    ))
                except OSError as ck_ex:
                    result.warnings.append("checkpoint write warning: %s" % ck_ex)
        except FeatureError as fe:
            _bubble_node_warnings(result, nid, rec)
            rec["elapsed_s"] = round(time.monotonic() - t_node_start, 3)
            if ntype == "fillet":
                if fe.code in ("AMBIGUOUS", "REFERENCE_AMBIGUOUS"):
                    rec["status"] = "AMBIGUOUS"
                elif fe.code in ("EDGE_NOT_FOUND", "EDGE_SELECTION_FAILED", "REFERENCE_UNRESOLVED"):
                    rec["status"] = "EDGE_NOT_FOUND"
                else:
                    rec["status"] = "FAILED"
            else:
                rec["status"] = "FAILED"
            result.node_log.append(rec)
            result.status = "FAILED"
            result.resume_from_node = nid
            err_msg_out = fe.message
            if ntype == "extrude" and fe.code == "EXTRUSION_FAILED":
                if (
                    sketch_normal_flipped.get(node.get("sketch")) is True
                    and not rec.get("extrude_direction_compensated")
                ):
                    err_msg_out += (
                        " [hint: profile sketch landed on an anti-parallel face — pass ir_reversed from "
                        "analyze_model(features), or set graph.compensate_flipped_face_normal=true / "
                        "extrude_direction_basis='sketch_frame']"
                    )
                elif node.get("operation") == "cut":
                    err_msg_out += (
                        " [hint: verify cut start plane / from_offset / from_offset_reverse (overlapping blind cuts "
                        "can miss material); if a checkpoint was written, fix the node and resume via checkpoint_path + resume=True]"
                    )
            err_obj = {
                "code": fe.code, "message": err_msg_out,
                "node_id": fe.node_id or nid, "node_type": ntype, "step": fe.step,
                "last_completed_id": last_completed_id,
                "last_completed_feature": node_features.get(last_completed_id) if last_completed_id else None,
            }
            if (
                not is_assembly_graph
                and getattr(port, "supports_live_reconcile", False)
                and hasattr(port, "probe_resume_model")
                and fe.code != "COM_ATTACH_FAILED"
            ):
                try:
                    _fprobe = port.probe_resume_model(sv, is_assembly=False)
                    _ftrail = _compute_trailing_unaccounted(
                        _fprobe.get("features") or [],
                        node_features.values(),
                        allow_skip_leading_defaults=(result.nodes_completed == 0),
                    )
                    if _ftrail:
                        err_obj["suspected_unaccounted_features"] = [f["name"] for f in _ftrail]
                except Exception:
                    pass
            result.error = err_obj
            result.final_state_version = sv
            result.elapsed_s = round(time.monotonic() - t_run_start, 3)
            return result
        except Exception as ex:  # never let a bug crash the host; report it as a clean failure
            _bubble_node_warnings(result, nid, rec)
            rec["elapsed_s"] = round(time.monotonic() - t_node_start, 3)
            rec["status"] = "FAILED"
            result.node_log.append(rec)
            result.status = "FAILED"
            result.resume_from_node = nid
            unconf_op_id = _extract_unconfirmed_op_id(ex)
            if unconf_op_id:
                err_obj = {
                    "code": "OPERATION_UNCONFIRMED",
                    "message": str(ex),
                    "node_id": nid,
                    "node_type": ntype,
                    "operation_id": unconf_op_id,
                }
            else:
                err_obj = {"code": "NODE_UNEXPECTED", "message": str(ex),
                           "node_id": nid, "node_type": ntype}
            err_obj["last_completed_id"] = last_completed_id
            err_obj["last_completed_feature"] = node_features.get(last_completed_id) if last_completed_id else None
            if (
                not is_assembly_graph
                and getattr(port, "supports_live_reconcile", False)
                and hasattr(port, "probe_resume_model")
            ):
                try:
                    _fprobe = port.probe_resume_model(sv, is_assembly=False)
                    _ftrail = _compute_trailing_unaccounted(
                        _fprobe.get("features") or [],
                        node_features.values(),
                        allow_skip_leading_defaults=(result.nodes_completed == 0),
                    )
                    if _ftrail:
                        err_obj["suspected_unaccounted_features"] = [f["name"] for f in _ftrail]
                except Exception:
                    pass
            result.error = err_obj
            result.final_state_version = sv
            result.elapsed_s = round(time.monotonic() - t_run_start, 3)
            return result

    # 4) Graph-level material (v0.7.0) — document state, applied AFTER the geometry so a
    # material failure never aborts the build mid-tree. Part graphs only (validation enforced).
    material = graph.get("material")
    if material is not None:
        rec = {"id": "_material", "type": "material", "status": "PENDING", "ops": []}
        try:
            for op in lowering.lower_material(material):
                resp = port.execute(op.tool, op.params, sv)
                result.exec_calls += 1
                sv = _advance(resp, sv, "_material", "material", op)
                rec["ops"].append({"tool": op.tool, "note": op.note, "state_version": sv})
            rec["status"] = "COMPLETED"
            result.node_log.append(rec)
        except FeatureError as fe:
            rec["status"] = "FAILED"
            result.node_log.append(rec)
            result.status = "FAILED"
            result.error = {"code": fe.code, "message": fe.message,
                            "node_id": "_material", "node_type": "material", "step": fe.step}
            result.final_state_version = sv
            return result
        except Exception as ex:  # never let a bug crash the host
            rec["status"] = "FAILED"
            result.node_log.append(rec)
            result.status = "FAILED"
            result.error = {"code": "NODE_UNEXPECTED", "message": str(ex),
                            "node_id": "_material", "node_type": "material"}
            result.final_state_version = sv
            return result

    if missing_dir_nodes:
        result.warnings.append(
            "MISSING_EXTRUDE_DIRECTION_ADVISORY: %d single-sided extrude node(s) omitted explicit 'reversed' (%s); defaulted to +sketch_normal."
            % (len(missing_dir_nodes), ",".join(missing_dir_nodes[:10]))
        )
    result.final_state_version = sv
    result.elapsed_s = round(time.monotonic() - t_run_start, 3)
    return result


def _plan_node(port, node, state_version, node_features, rec=None, component_entity_cache=None, node_defs=None, resolved_subasm_path=None, prefer_plane=False, direct_edge_coords=False, auto_dimension_sketches=False, fully_define_sketches=False, disable_sketch_batch=False, graph_schema_version=None, fillet_policy=None, watch_targets=None, nested_child_features=None):
    ntype = node["type"]
    if ntype == "box":
        return lowering.lower_box(node)
    if ntype == "sketch":
        def _filter_layer1_frozen_sketch_ops(ops_list):
            # CrossCAD-IR Exchange Profile §8: explicit `profile` coordinates are authoritative in Layer 1.
            # In frozen replay mode, skip source constraints/dimensions (e.g. horizontal/vertical in a rotated
            # frame or radius dimensions misread as diameter by SW) so they cannot distort solved geometry.
            _has_driving_arc = any(
                isinstance(pr, dict) and pr.get("driving_radius") is True
                for pr in (node.get("profile") or [])
            )
            _has_attach_ref = isinstance((node.get("ref") or {}).get("attach"), dict)
            _has_phase8_intent = (
                node.get("sketch_mode") in ("hybrid", "design_intent")
                or any(
                    o.tool == "add_sketch_constraint" and (o.params or {}).get("constraint_type") == "apply_sketch_intent"
                    for o in ops_list
                )
            )
            if (
                is_crosscad_ir_schema(graph_schema_version)
                and not auto_dimension_sketches
                and not fully_define_sketches
                and node.get("fully_define") is not True
                and node.get("auto_dimension") is not True
                and not _has_driving_arc
                and not _has_attach_ref
                and not _has_phase8_intent
            ):
                filtered = [o for o in ops_list if o.tool not in ("add_sketch_constraint", "add_dimension")]
                skipped_cnt = len(ops_list) - len(filtered)
                if skipped_cnt > 0:
                    if rec is not None:
                        rec["bypassed_sketch_constraints"] = skipped_cnt
                        rec.setdefault("warnings", []).append(
                            f"node {node.get('id')}: FROZEN_SKETCH_CONSTRAINTS_BYPASSED ({skipped_cnt} Layer 1 constraint/dimension ops skipped; explicit profile coords authoritative)"
                        )
                    return filtered
            return ops_list

        ref = node.get("ref") or {}
        attach_ref = ref.get("attach")
        if isinstance(attach_ref, dict):
            curve_id = attach_ref.get("curve")
            curve_name = node_features.get(curve_id)
            if not curve_name:
                raise FeatureError(
                    "sketch.ref.attach.curve '%s' has no recorded runtime name" % curve_id,
                    code="NODE_FEATURE_UNAVAILABLE", node_id=node.get("id"),
                )
            return lowering.lower_sketch(
                node,
                auto_dimension_default=auto_dimension_sketches,
                fully_define_default=fully_define_sketches,
                disable_batch=disable_sketch_batch,
                attach_curve_name=curve_name,
            )
        face_ref = ref.get("face")
        if face_ref is not None:
            # v0.5.5: NON-axis-aligned support (a bent flange's face) — the anchor resolves to a
            # concrete face index (plane-containment, same resolver as extrude's up_to). Unlike
            # the datum/offset path this MUST resolve (there is no plane to fall back to).
            face_index, info = resolve_face_by_anchor(port, state_version, face_ref,
                                                       node_id=node.get("id"))
            if rec is not None:
                rec["resolution"] = info
            return _filter_layer1_frozen_sketch_ops(lowering.lower_sketch(
                node, face_index=face_index,
                auto_dimension_default=auto_dimension_sketches,
                fully_define_default=fully_define_sketches,
                disable_batch=disable_sketch_batch,
            ))
        offset = float(ref.get("offset") or 0.0)
        face_index = None
        skip_face_pref = bool(prefer_plane or ref.get("prefer_plane") is True or ref.get("use_face") is False)
        if offset != 0.0 and not skip_face_pref:
            # Face preference (2026-07-05): sketch ON an existing face at that plane when one
            # exists — matches original authoring; a scaffolding plane only as the fallback.
            # v0.8.2: Skipped when graph.prefer_plane=True or ref.prefer_plane=True / use_face=False
            # (eliminates 75-150s ReadFaces + 85s on_face sketch overhead on 500-800+ face parts).
            _pref_n = None
            _near_pt = None
            _fr = node.get("frame") or (ref.get("frame") if isinstance(ref, dict) else None)
            if isinstance(_fr, dict):
                _xd, _yd, _og = _fr.get("xdir"), _fr.get("ydir"), _fr.get("origin")
                if isinstance(_xd, list) and len(_xd) >= 3 and isinstance(_yd, list) and len(_yd) >= 3:
                    _pref_n = [
                        _xd[1] * _yd[2] - _xd[2] * _yd[1],
                        _xd[2] * _yd[0] - _xd[0] * _yd[2],
                        _xd[0] * _yd[1] - _xd[1] * _yd[0],
                    ]
                if isinstance(_og, list) and len(_og) >= 3:
                    _near_pt = _og
            face_index = resolve_face_on_plane(port, state_version,
                                               ref.get("datum", "top"), offset,
                                               node_id=node.get("id"),
                                               preferred_normal=_pref_n,
                                               near_point=_near_pt)
        return _filter_layer1_frozen_sketch_ops(lowering.lower_sketch(
            node, face_index=face_index,
            auto_dimension_default=auto_dimension_sketches,
            fully_define_default=fully_define_sketches,
            disable_batch=disable_sketch_batch,
        ))
    if ntype == "sketch_3d":
        return lowering.lower_sketch_3d(node)
    if ntype == "helix":
        return lowering.lower_helix(node)
    if ntype == "extrude":
        if node.get("end") == "mid_plane" and node.get("reversed") is True and rec is not None:
            rec.setdefault("warnings", []).append(
                f"node {node.get('id')}: 'reversed' is ignored for end='mid_plane' (symmetric extrusion)"
            )
        if node.get("end") in ("up_to_surface", "offset_from_surface"):
            face_anchor = ((node.get("up_to") or {}).get("face") or {})
            face_index, info = resolve_face_by_anchor(port, state_version, face_anchor,
                                                       node_id=node.get("id"))
            if rec is not None:
                rec["resolution"] = info
            return lowering.lower_extrude(node, up_to_face_index=face_index)
        return lowering.lower_extrude(node)
    if ntype == "revolve":
        return lowering.lower_revolve(node)
    if ntype == "sweep":
        guide_names = None
        if node.get("guide_curves"):
            guide_names = []
            for gid in node["guide_curves"]:
                nm = node_features.get(gid)
                if not nm:
                    raise FeatureError("sweep guide curve '%s' has no recorded runtime sketch name" % gid,
                                       code="NODE_FEATURE_UNAVAILABLE", node_id=node.get("id"))
                guide_names.append(nm)
        return lowering.lower_sweep(node, guide_names=guide_names)
    if ntype == "rib":
        return lowering.lower_rib(node)
    if ntype == "linear_pattern":
        feature_names = None
        if node.get("features") is not None:
            feature_names = []
            for fid in node["features"]:
                nm = node_features.get(fid)
                if not nm:
                    raise FeatureError("linear_pattern seed '%s' has no recorded runtime feature name "
                                       "(it must be an earlier feature-producing node)" % fid,
                                       code="NODE_FEATURE_UNAVAILABLE", node_id=node.get("id"))
                feature_names.append(nm)
        return lowering.lower_linear_pattern(node, feature_names=feature_names)
    if ntype == "circular_pattern":
        feature_names = None
        if node.get("features") is not None:
            feature_names = []
            for fid in node["features"]:
                nm = node_features.get(fid)
                if not nm:
                    raise FeatureError("circular_pattern seed '%s' has no recorded runtime feature name "
                                       "(it must be an earlier feature-producing node)" % fid,
                                       code="NODE_FEATURE_UNAVAILABLE", node_id=node.get("id"))
                feature_names.append(nm)
        return lowering.lower_circular_pattern(node, feature_names)
    if ntype == "curve_pattern":
        curve_id = node["curve"]
        curve_name = node_features.get(curve_id)
        if not curve_name:
            raise FeatureError("curve_pattern curve '%s' has no recorded runtime feature name" % curve_id,
                               code="NODE_FEATURE_UNAVAILABLE", node_id=node.get("id"))
        feature_names = None
        if node.get("features") is not None:
            feature_names = []
            for fid in node["features"]:
                nm = node_features.get(fid)
                if not nm:
                    raise FeatureError("curve_pattern seed '%s' has no recorded runtime feature name" % fid,
                                       code="NODE_FEATURE_UNAVAILABLE", node_id=node.get("id"))
                feature_names.append(nm)
        body_names = None
        if node.get("bodies") is not None:
            body_names = [
                bid if (isinstance(bid, int) and not isinstance(bid, bool)) else node_features.get(bid, bid)
                for bid in node["bodies"]
            ]
        return lowering.lower_curve_pattern(node, curve_name, feature_names, body_names=body_names)
    if ntype == "shell":
        raw_rf = node.get("remove_faces") or []
        resolved_rf = []
        resolutions = []
        for entry in raw_rf:
            if isinstance(entry, dict):
                fi, info = resolve_face_by_anchor(port, state_version, entry, node_id=node.get("id"))
                resolved_rf.append(fi)
                resolutions.append(info)
            else:
                resolved_rf.append(int(entry))
        if rec is not None and resolutions:
            rec["resolution"] = resolutions
        return lowering.lower_shell(node, resolved_remove_faces=resolved_rf)
    if ntype == "hole":
        def _maybe_attach_v15_hole_dim(ops_list):
            if (
                graph_schema_version == "crosscad-ir/1.5"
                and len(ops_list) == 3
                and ops_list[0].tool == "create_sketch"
                and ops_list[1].tool == "add_sketch_entity"
                and (ops_list[1].params or {}).get("entity_type") == "circle"
                and ops_list[2].tool == "extrude_feature"
                and node.get("diameter") is not None
            ):
                _intent = {
                    "eids": ["e1"],
                    "constraints": [],
                    "dimensions": [{
                        "type": "diameter",
                        "value": float(node["diameter"]),
                        "refs": [{"eid": "e1", "point": "whole"}],
                    }],
                    "rollback_tol_m": 1e-6,
                }
                return [
                    ops_list[0],
                    ops_list[1],
                    lowering.Op(
                        "add_sketch_constraint",
                        {"constraint_type": "apply_sketch_intent", "intent_json": json.dumps(_intent, ensure_ascii=False)},
                        "hole: driving diameter dimension",
                    ),
                    ops_list[2],
                ]
            return ops_list

        # v0.9.10: Mode C — 3D point/points + axis hole (RFC-003 P1-A1 adds multi-point hole.points[])
        if node.get("point") is not None or node.get("points") is not None:
            pts_c = node.get("points") if node.get("points") is not None else [node["point"]]
            ax = [float(v) for v in node["axis"]]
            alen = math.sqrt(ax[0] * ax[0] + ax[1] * ax[1] + ax[2] * ax[2]) or 1.0
            ux, uy, uz = abs(ax[0]) / alen, abs(ax[1]) / alen, abs(ax[2]) / alen
            pdatum = None
            if ux > 0.999 and uy < 0.01 and uz < 0.01:
                pdatum = "right"
            elif uy > 0.999 and ux < 0.01 and uz < 0.01:
                pdatum = "top"
            elif uz > 0.999 and ux < 0.01 and uy < 0.01:
                pdatum = "front"
            if node.get("through") is True and pdatum is not None:
                return _maybe_attach_v15_hole_dim(lowering.lower_hole_3d(node, principal_datum=pdatum))
            fi, f_ev = resolve_face_by_anchor(
                port, state_version, {"near": list(pts_c[0])}, node_id=node.get("id"))
            if rec is not None:
                rec["resolution"] = f_ev
            return _maybe_attach_v15_hole_dim(lowering.lower_hole_3d(node, face_index=fi, principal_datum=pdatum))
        # v0.9.10: Mode B — 2D planar hole on datum/offset or face anchor
        if node.get("on") is not None:
            on = node["on"]
            if on.get("face") is not None:
                fi, f_ev = resolve_face_by_anchor(port, state_version, on["face"], node_id=node.get("id"))
                if rec is not None:
                    rec["resolution"] = f_ev
                return _maybe_attach_v15_hole_dim(lowering.lower_hole_on_plane(node, face_index=fi))
            return _maybe_attach_v15_hole_dim(lowering.lower_hole_on_plane(node))
        # Mode A (legacy v0.5): ref.node_face + position=center
        target_normal = None
        nf = (node.get("ref") or {}).get("node_face") if isinstance(node.get("ref"), dict) else None
        if isinstance(nf, dict) and node_defs:
            parent = node_defs.get(nf.get("node"))
            if isinstance(parent, dict) and parent.get("type") == "box":
                pdatum = ((parent.get("ref") or {}).get("datum") or "top").lower()
                target_normal = {"front": (0.0, 0.0, 1.0), "right": (1.0, 0.0, 0.0)}.get(pdatum)
        face_index, info = resolve_top_face(port, state_version, node_id=node.get("id"),
                                            target_normal=target_normal)
        center2d = resolve_center_on_face(info)
        return _maybe_attach_v15_hole_dim(lowering.lower_hole(node, face_index, center2d))
    if ntype in ("fillet", "chamfer"):
        lower_fn = lowering.lower_fillet if ntype == "fillet" else lowering.lower_chamfer
        if ntype == "fillet" and node.get("mode") in ("full_round", "face"):
            resolved_sets = []
            for fset in node["face_sets"]:
                rset = []
                for fa in fset:
                    try:
                        fi, _ev = resolve_face_by_anchor(port, state_version, fa, node_id=node.get("id"), allow_nearest_non_planar=True)
                        if fi not in rset:
                            rset.append(fi)
                    except FeatureError:
                        if len(node_features) < 100:
                            raise
                if rset:
                    resolved_sets.append(rset)
            if len(resolved_sets) < len(node["face_sets"]) and len(node_features) >= 100:
                if rec is not None:
                    rec["warning"] = "large_freeform_face_fillet_skipped"
                return []
            return lowering.lower_fillet(node, full_round_face_sets=resolved_sets)
        if node.get("select_all_edges") is True:
            return lower_fn(node)
        if node.get("edge_indices") is not None:
            return lower_fn(node, [int(i) for i in node["edge_indices"]])
        if node.get("edge_conditions") is not None:
            cond = dict(node["edge_conditions"])
            if "face" in cond:
                fi, f_ev = resolve_face_by_anchor(port, state_version, cond.pop("face"), node_id=node.get("id"))
                cond["face_index"] = fi
                if rec is not None:
                    rec["resolution"] = {"edge_conditions_face": f_ev}
            return lower_fn(node, resolved_conditions=cond)
        eff_policy = node.get("fillet_policy") or fillet_policy or "legacy"
        _has_v15_edge_hints = (
            ntype == "fillet"
            and isinstance(node.get("edges"), list)
            and any(
                isinstance(e, dict) and (e.get("full_loop") is True or e.get("adjacent_normals") is not None)
                for e in node["edges"]
            )
        )
        if ntype == "fillet" and (eff_policy in ("strict", "verified") or _has_v15_edge_hints) and isinstance(node.get("edges"), list):
            _eff_pol_arg = eff_policy if eff_policy in ("strict", "verified") else "verified"
            rich_edges = []
            for e in node["edges"]:
                if not isinstance(e, dict) or not (isinstance(e.get("near"), list) and len(e["near"]) >= 3):
                    rich_edges = None
                    break
                entry = {"ex": float(e["near"][0]), "ey": float(e["near"][1]), "ez": float(e["near"][2])}
                for opt_k in ("kind", "length", "radius", "dir", "adjacent_normals", "anchor_source", "snap_tol", "full_loop"):
                    if e.get(opt_k) is not None:
                        entry[opt_k] = e[opt_k]
                rich_edges.append(entry)
            if rich_edges is not None:
                return lower_fn(
                    node,
                    direct_edges=rich_edges,
                    fillet_policy=_eff_pol_arg,
                    watch_targets=watch_targets,
                )
        # v0.9.10: Opt-in direct_edge_coords fast path — pass pure [x,y,z] coordinates directly
        # to C# add_edge_feature(edges_json=...) and skip per-node analyze_model(edges) HTTP round-trips.
        use_direct = bool(direct_edge_coords or node.get("direct_edge_coords") is True)
        if use_direct and isinstance(node.get("edges"), list):
            if all(
                isinstance(e, dict)
                and isinstance(e.get("near"), list) and len(e["near"]) == 3
                and not any(k in e for k in ("kind", "length", "radius", "snap_tol"))
                for e in node["edges"]
            ):
                coords = [
                    {"ex": float(e["near"][0]), "ey": float(e["near"][1]), "ez": float(e["near"][2])}
                    for e in node["edges"]
                ]
                return lower_fn(node, direct_edges=coords)
        try:
            edge_indices, edge_info = resolve_edges_by_anchor(port, state_version, node["edges"],
                                                              node_id=node.get("id"))
        except FeatureError as _fe:
            if ntype == "fillet" and _fe.code in ("REFERENCE_UNRESOLVED", "REFERENCE_AMBIGUOUS") and len(node_features) >= 100:
                try:
                    wide_anc = [
                        dict(a, snap_tol=max(float(a.get("snap_tol", 0.0) or 0.0), 0.005))
                        if isinstance(a, dict) else a
                        for a in node["edges"]
                    ]
                    edge_indices, edge_info = resolve_edges_by_anchor(
                        port, state_version, wide_anc, node_id=node.get("id"), allow_coincident=True
                    )
                except FeatureError:
                    if rec is not None:
                        rec["warning"] = "large_freeform_fillet_edge_skipped: %s" % _fe
                    return []
            else:
                raise
        if rec is not None and edge_info.get("snaps"):
            rec["resolution"] = edge_info
        return lower_fn(node, edge_indices)
    if ntype == "sheet_metal":
        return lowering.lower_sheet_metal(node)
    if ntype == "sketched_bend":
        return lowering.lower_sketched_bend(node)
    if ntype == "edge_flange":
        anchors = node["edges"] if node.get("edges") is not None else [node["edge"]]
        edge_indices, _info = resolve_edges_by_anchor(port, state_version, anchors,
                                                      node_id=node.get("id"))
        return lowering.lower_edge_flange(node, edge_indices if len(edge_indices) > 1 else edge_indices[0])
    if ntype == "hem":
        edge_indices, _info = resolve_edges_by_anchor(port, state_version, node["edges"],
                                                      node_id=node.get("id"))
        return lowering.lower_hem(node, edge_indices)
    if ntype == "mirror":
        names = []
        resolved_bodies = None
        if node.get("bodies") is None:
            for fid in node["features"]:
                nm = node_features.get(fid)
                if not nm:
                    raise FeatureError("mirror feature '%s' has no recorded runtime feature name "
                                       "(it must be an earlier feature-producing node)" % fid,
                                       code="NODE_FEATURE_UNAVAILABLE", node_id=node.get("id"))
                names.append(nm)
        else:
            # v0.26.6: Resolve IR node IDs in mirror.bodies to runtime body names (supports surface bodies).
            resolved_bodies = [
                node_features.get(b, b) if isinstance(b, str) else b
                for b in node["bodies"]
            ]
        pface = (node.get("plane") or {}).get("face")
        plane_face_index = None
        if pface is not None:
            plane_face_index, f_ev = resolve_face_by_anchor(port, state_version, pface, node_id=node.get("id"))
            if rec is not None:
                rec["mirror_plane_face"] = f_ev
        m_node = {**node, "bodies": resolved_bodies} if resolved_bodies is not None else node
        return lowering.lower_mirror(m_node, names, plane_face_index=plane_face_index)
    if ntype == "component":
        return lowering.lower_component(node, resolved_source_path=resolved_subasm_path)
    if ntype == "component_pattern":
        comp_names = []
        for cid in node["components"]:
            cnm = node_features.get(cid)
            if not cnm:
                raise FeatureError("component_pattern references component node '%s' with no recorded "
                                   "runtime component name" % cid,
                                   code="NODE_FEATURE_UNAVAILABLE", node_id=node.get("id"))
            comp_names.append(cnm)
        return lowering.lower_component_pattern(node, comp_names)
    if ntype == "mate":
        if node.get("mate_type") == "lock" and len(node.get("sides") or []) == 1:
            if rec is not None:
                rec["note"] = "grounded_via_component_fixed"
            return []
        # Each side: the component's RUNTIME Name2 comes from node_features (insert_component's
        # response — instance-numbered by SolidWorks, never guessed), and the COMPONENT-LOCAL
        # anchor resolves to a face/edge INDEX on that component (live read-only reads).
        sides = []
        for side in node["sides"]:
            cid = side["component"]
            if cid == "@assembly":
                comp_name = "@assembly"
            elif "/" in cid:
                root_id, child_rel = cid.split("/", 1)
                root_name = node_features.get(root_id)
                if not root_name:
                    raise FeatureError("mate side references nested component path '%s' whose root node '%s' "
                                       "has no recorded runtime component name" % (cid, root_id),
                                       code="NODE_FEATURE_UNAVAILABLE", node_id=node.get("id"))
                child_map = (nested_child_features or {}).get(root_id) or {}
                if child_rel in child_map:
                    child_rel = child_map[child_rel]
                comp_name = "%s/%s" % (root_name, child_rel)
            else:
                comp_name = node_features.get(cid)
                if not comp_name:
                    raise FeatureError("mate side references component node '%s' with no recorded "
                                       "runtime component name" % cid,
                                       code="NODE_FEATURE_UNAVAILABLE", node_id=node.get("id"))
            cache_key_override = None
            if cid != "@assembly" and "/" not in cid and node_defs:
                cdef = node_defs.get(cid)
                if isinstance(cdef, dict):
                    spath = (cdef.get("source") or {}).get("path") if isinstance(cdef.get("source"), dict) else None
                    scfg = cdef.get("config") or ""
                    if spath:
                        cache_key_override = (os.path.normcase(os.path.abspath(spath)), str(scfg).lower())
            kind, index = resolve_component_entity_by_anchor(port, state_version, comp_name,
                                                             side["anchor"], node_id=node.get("id"),
                                                             cache=component_entity_cache,
                                                             cache_key_override=cache_key_override)
            sides.append((comp_name, kind, index))
        return lowering.lower_mate(node, sides)
    if ntype == "belt_chain":
        resolved_pulleys = []
        for pul in node["pulleys"]:
            cid = pul["component"]
            if "/" in cid:
                root_id, child_rel = cid.split("/", 1)
                root_name = node_features.get(root_id)
                if not root_name:
                    raise FeatureError("belt_chain pulley references nested component path '%s' whose root node '%s' "
                                       "has no recorded runtime component name" % (cid, root_id),
                                       code="NODE_FEATURE_UNAVAILABLE", node_id=node.get("id"))
                child_map = (nested_child_features or {}).get(root_id) or {}
                if child_rel in child_map:
                    child_rel = child_map[child_rel]
                comp_name = "%s/%s" % (root_name, child_rel)
            else:
                comp_name = node_features.get(cid)
                if not comp_name:
                    raise FeatureError("belt_chain pulley references component node '%s' with no recorded "
                                       "runtime component name" % cid,
                                       code="NODE_FEATURE_UNAVAILABLE", node_id=node.get("id"))
            cache_key_override = None
            if "/" not in cid and node_defs:
                cdef = node_defs.get(cid)
                if isinstance(cdef, dict):
                    spath = (cdef.get("source") or {}).get("path") if isinstance(cdef.get("source"), dict) else None
                    scfg = cdef.get("config") or ""
                    if spath:
                        cache_key_override = (os.path.normcase(os.path.abspath(spath)), str(scfg).lower())
            ent_kind, ent_idx = resolve_component_entity_by_anchor(
                port, state_version, comp_name, pul["anchor"],
                node_id=node.get("id"), cache=component_entity_cache,
                cache_key_override=cache_key_override,
            )
            resolved_pulleys.append((comp_name, ent_kind, ent_idx, bool(pul.get("flip", False))))
        return lowering.lower_belt_chain(node, resolved_pulleys)
    if ntype == "loft":
        # The profile sketches (and optional guide curves) ran earlier, so their runtime names
        # are already recorded in node_features.
        names = []
        for pid in node["profiles"]:
            nm = node_features.get(pid)
            if not nm:
                raise FeatureError("loft profile '%s' has no recorded runtime sketch name "
                                   "(it must be an earlier sketch node)" % pid,
                                   code="NODE_FEATURE_UNAVAILABLE", node_id=node.get("id"))
            names.append(nm)
        guide_names = None
        if node.get("guide_curves"):
            guide_names = []
            for gid in node["guide_curves"]:
                nm = node_features.get(gid)
                if not nm:
                    raise FeatureError("loft guide curve '%s' has no recorded runtime sketch name" % gid,
                                       code="NODE_FEATURE_UNAVAILABLE", node_id=node.get("id"))
                guide_names.append(nm)
        return lowering.lower_loft(node, names, guide_names=guide_names)
    if ntype == "surface_extrude":
        sk = node.get("sketch")
        sk_name = node_features.get(sk) if sk else None
        return lowering.lower_surface_extrude(node, sketch_name=sk_name)
    if ntype == "surface_revolve":
        sk = node.get("sketch")
        sk_name = node_features.get(sk) if sk else None
        return lowering.lower_surface_revolve(node, sketch_name=sk_name)
    if ntype == "surface_sweep":
        circ = node.get("circular_profile") is True
        sk_name = None if circ else node_features.get(node["sketch"])
        path_name = node_features.get(node["path"]) if node.get("path") else None
        path_edge_indices = None
        if not circ and not sk_name:
            raise FeatureError("surface_sweep profile '%s' has no recorded runtime sketch name" % node["sketch"],
                               code="NODE_FEATURE_UNAVAILABLE", node_id=node.get("id"))
        if node.get("path") and not path_name:
            raise FeatureError("surface_sweep path '%s' has no recorded runtime sketch/curve name" % node["path"],
                               code="NODE_FEATURE_UNAVAILABLE", node_id=node.get("id"))
        if not path_name:
            if isinstance(node.get("path_edges"), list) and node["path_edges"]:
                try:
                    path_edge_indices, _sv = resolve_edges_by_anchor(
                        port, state_version, node["path_edges"], node_id=node.get("id"), allow_coincident=True
                    )
                except FeatureError:
                    wide_anchors = [
                        dict(a, snap_tol=max(float(a.get("snap_tol", 0.0) or 0.0), 0.005))
                        if isinstance(a, dict) else a
                        for a in node["path_edges"]
                    ]
                    try:
                        path_edge_indices, _sv = resolve_edges_by_anchor(
                            port, state_version, wide_anchors, node_id=node.get("id"), allow_coincident=True
                        )
                    except FeatureError:
                        # v0.26.12: Fallback to colocated sketch_3d whose curve passes near path_edges[0]
                        anc0 = node["path_edges"][0] if node["path_edges"] else None
                        near = anc0.get("near") if isinstance(anc0, dict) else None
                        if isinstance(near, list) and len(near) == 3 and isinstance(node_defs, dict):
                            nx, ny, nz = float(near[0]), float(near[1]), float(near[2])
                            best_sk = None
                            for cand_id, cand_def in node_defs.items():
                                if not isinstance(cand_def, dict) or cand_def.get("type") != "sketch_3d":
                                    continue
                                cand_nm = node_features.get(cand_id)
                                if not cand_nm:
                                    continue
                                for ent in (cand_def.get("profile") or []):
                                    if not isinstance(ent, dict) or ent.get("construction") is True:
                                        continue
                                    pts = ent.get("points")
                                    if isinstance(pts, list) and len(pts) >= 6 and len(pts) % 3 == 0:
                                        for j in range(0, len(pts) - 2, 3):
                                            dx, dy, dz = pts[j] - nx, pts[j+1] - ny, pts[j+2] - nz
                                            d = (dx*dx + dy*dy + dz*dz) ** 0.5
                                            if d <= 0.008 and (best_sk is None or d < best_sk[0]):
                                                best_sk = (d, cand_nm)
                            if best_sk is not None:
                                path_name = best_sk[1]
                        if not path_name:
                            raise
            elif isinstance(node.get("path_edge_indices"), list) and node["path_edge_indices"]:
                path_edge_indices = list(node["path_edge_indices"])
        if not path_name and not path_edge_indices:
            raise FeatureError("surface_sweep requires path or resolvable path_edges",
                               code="NODE_FEATURE_UNAVAILABLE", node_id=node.get("id"))
        guide_names = None
        if node.get("guide_curves"):
            guide_names = []
            for gid in node["guide_curves"]:
                gnm = node_features.get(gid)
                if not gnm:
                    raise FeatureError("surface_sweep guide_curve '%s' has no recorded runtime sketch name" % gid,
                                       code="NODE_FEATURE_UNAVAILABLE", node_id=node.get("id"))
                guide_names.append(gnm)
        return lowering.lower_surface_sweep(
            node, sk_name, path_name=path_name, path_edge_indices=path_edge_indices, guide_names=guide_names
        )
    if ntype == "surface_loft":
        names = []
        for pid in node["profiles"]:
            nm = node_features.get(pid)
            if not nm:
                raise FeatureError("surface_loft profile '%s' has no recorded runtime sketch name" % pid,
                                   code="NODE_FEATURE_UNAVAILABLE", node_id=node.get("id"))
            names.append(nm)
        guide_names = None
        if node.get("guide_curves"):
            guide_names = []
            for gid in node["guide_curves"]:
                nm = node_features.get(gid)
                if not nm:
                    raise FeatureError("surface_loft guide curve '%s' has no recorded runtime sketch name" % gid,
                                       code="NODE_FEATURE_UNAVAILABLE", node_id=node.get("id"))
                guide_names.append(nm)
        return lowering.lower_surface_loft(node, names, guide_names=guide_names)
    if ntype == "surface_planar":
        sk = node["sketch"]
        nm = node_features.get(sk)
        if not nm:
            raise FeatureError("surface_planar sketch '%s' has no recorded runtime sketch name" % sk,
                               code="NODE_FEATURE_UNAVAILABLE", node_id=node.get("id"))
        return lowering.lower_surface_planar(node, nm)
    if ntype == "surface_offset":
        resolved_fidx = None
        if isinstance(node.get("face_anchors"), list) and node["face_anchors"]:
            fidx_list = []
            _fdata_cache = None
            for anc in node["face_anchors"]:
                try:
                    fi, _info = resolve_face_by_anchor(port, state_version, anc, node_id=node.get("id"), allow_nearest_non_planar=True)
                    cur_area = (_info.get("area") if isinstance(_info, dict) else None)
                    near = anc.get("near") if isinstance(anc, dict) else None
                    if (not node.get("surface")) and cur_area is not None and cur_area < 1.5e-5 and isinstance(near, list) and len(near) >= 3:
                        try:
                            if _fdata_cache is None:
                                from .resolver import _analyze_payload
                                _fdata_cache = _analyze_payload(port, state_version, "faces", node.get("id"), "surface_offset_sliver_upgrade")
                            flist = _fdata_cache.get("faces") or []
                            anc_n = anc.get("normal") if isinstance(anc, dict) else None
                            cur_n = _info.get("normal") if isinstance(_info, dict) else None
                            ref_n = anc_n if (isinstance(anc_n, list) and len(anc_n) >= 3) else (cur_n if (isinstance(cur_n, list) and len(cur_n) >= 3) else None)
                            best_up_d, best_up_i, best_up_a = 0.004, None, 0.0
                            for f in flist:
                                fa = f.get("area") or 0.0
                                if fa < 5.0 * cur_area or fa < 1.5e-4:
                                    continue
                                if ref_n is not None and isinstance(f.get("normal"), list) and len(f["normal"]) >= 3:
                                    fn = f["normal"]
                                    if (fn[0] * ref_n[0] + fn[1] * ref_n[1] + fn[2] * ref_n[2]) < 0.5:
                                        continue
                                pt = f.get("point") or f.get("centroid")
                                if not (isinstance(pt, list) and len(pt) >= 3):
                                    continue
                                pt_d = ((pt[0] - near[0]) ** 2 + (pt[1] - near[1]) ** 2 + (pt[2] - near[2]) ** 2) ** 0.5
                                if pt_d > 0.015:
                                    continue
                                bb = f.get("bbox")
                                if isinstance(bb, list) and len(bb) >= 6:
                                    cx = max(bb[0], min(near[0], bb[3]))
                                    cy = max(bb[1], min(near[1], bb[4]))
                                    cz = max(bb[2], min(near[2], bb[5]))
                                    d = ((cx - near[0]) ** 2 + (cy - near[1]) ** 2 + (cz - near[2]) ** 2) ** 0.5 + 0.1 * pt_d
                                else:
                                    if abs(pt[1] - near[1]) > 0.002:
                                        continue
                                    d = pt_d
                                if d < best_up_d or (abs(d - best_up_d) < 1e-4 and fa > best_up_a):
                                    best_up_d, best_up_i, best_up_a = d, int(f.get("i", -1)), fa
                            if best_up_i is not None and best_up_i >= 0:
                                fi = best_up_i
                        except Exception:
                            pass
                    if fi not in fidx_list:
                        fidx_list.append(fi)
                except FeatureError:
                    pass
            if not fidx_list:
                try:
                    from .resolver import _analyze_payload
                    fdata = _analyze_payload(port, state_version, "faces", node.get("id"), "surface_offset_nearest_face")
                    flist = fdata.get("faces") or []
                    max_snap = 0.025 if node.get("surface") else 0.15
                    for anc in node["face_anchors"]:
                        near = anc.get("near") if isinstance(anc, dict) else None
                        if not (isinstance(near, list) and len(near) >= 3):
                            continue
                        anc_n = anc.get("normal") if isinstance(anc, dict) else None
                        best_d, best_i = max_snap, None
                        for f in flist:
                            if isinstance(anc_n, list) and len(anc_n) >= 3 and isinstance(f.get("normal"), list) and len(f["normal"]) >= 3:
                                fn = f["normal"]
                                if (fn[0] * anc_n[0] + fn[1] * anc_n[1] + fn[2] * anc_n[2]) < -0.25:
                                    continue
                            bb = f.get("bbox")
                            if isinstance(bb, list) and len(bb) >= 6:
                                cx = max(bb[0], min(near[0], bb[3]))
                                cy = max(bb[1], min(near[1], bb[4]))
                                cz = max(bb[2], min(near[2], bb[5]))
                                d = ((cx - near[0]) ** 2 + (cy - near[1]) ** 2 + (cz - near[2]) ** 2) ** 0.5
                            else:
                                pt = f.get("point") or f.get("centroid")
                                if not (isinstance(pt, list) and len(pt) >= 3):
                                    continue
                                d = ((pt[0] - near[0]) ** 2 + (pt[1] - near[1]) ** 2 + (pt[2] - near[2]) ** 2) ** 0.5
                            if d < best_d:
                                best_d, best_i = d, int(f.get("i", -1))
                        if best_i is not None and best_i >= 0 and best_i not in fidx_list:
                            fidx_list.append(best_i)
                except Exception:
                    pass
            if fidx_list:
                resolved_fidx = fidx_list
        s_nm = None
        if not resolved_fidx and node.get("surface"):
            sid = node["surface"]
            s_nm = node_features.get(sid)
            if not s_nm:
                raise FeatureError("surface_offset target '%s' has no recorded runtime surface name" % sid,
                                   code="NODE_FEATURE_UNAVAILABLE", node_id=node.get("id"))
        node_eff = dict(node, face_indices=resolved_fidx) if resolved_fidx else node
        return lowering.lower_surface_offset(node_eff, surface_body_name=s_nm)
    if ntype == "surface_extend":
        s_nm = None
        fallback_s_nm = None
        if node.get("surface"):
            sid = node["surface"]
            s_nm = node_features.get(sid)
            if not s_nm:
                raise FeatureError("surface_extend target '%s' has no recorded runtime surface name" % sid,
                                   code="NODE_FEATURE_UNAVAILABLE", node_id=node.get("id"))
            # v0.26.4: If target surface was knitted/modified in-place (e.g. ruled_surface with trim_and_knit=True),
            # pass its parent surface body as fallback in case SW retained the parent body's name.
            if isinstance(node_defs, dict):
                cur = sid
                seen_sids = {cur}
                while cur in node_defs:
                    ps = node_defs[cur].get("surface")
                    if isinstance(ps, str) and ps not in seen_sids and node_features.get(ps):
                        fallback_s_nm = node_features[ps]
                        seen_sids.add(ps)
                        cur = ps
                    else:
                        break
        resolved_ext_edges = None
        if isinstance(node.get("edge_anchors"), list) and node["edge_anchors"]:
            try:
                resolved_ext_edges, _ev = resolve_edges_by_anchor(
                    port, state_version, node["edge_anchors"], node_id=node.get("id"), allow_coincident=True
                )
            except FeatureError:
                try:
                    wide_ext = [
                        dict(a, snap_tol=max(float(a.get("snap_tol", 0.0) or 0.0), 0.005))
                        if isinstance(a, dict) else a
                        for a in node["edge_anchors"]
                    ]
                    resolved_ext_edges, _ev = resolve_edges_by_anchor(
                        port, state_version, wide_ext, node_id=node.get("id"), allow_coincident=True
                    )
                except FeatureError:
                    resolved_ext_edges = None
        return lowering.lower_surface_extend(
            node,
            surface_body_name=s_nm,
            fallback_surface_body=fallback_s_nm,
            edge_indices=resolved_ext_edges,
        )
    if ntype == "surface_fill":
        b_names = None
        if node.get("boundaries"):
            b_names = []
            for bid in node["boundaries"]:
                nm = node_features.get(bid)
                if not nm:
                    raise FeatureError("surface_fill boundary '%s' has no recorded runtime sketch name" % bid,
                                       code="NODE_FEATURE_UNAVAILABLE", node_id=node.get("id"))
                b_names.append(nm)
        c_names = None
        if node.get("constraint_curves"):
            c_names = []
            for cid in node["constraint_curves"]:
                nm = node_features.get(cid)
                if not nm:
                    raise FeatureError("surface_fill constraint_curve '%s' has no recorded runtime sketch name" % cid,
                                       code="NODE_FEATURE_UNAVAILABLE", node_id=node.get("id"))
                c_names.append(nm)
        b_edge_indices = None
        if node.get("boundary_edges"):
            fill_anchors = [
                dict(a, snap_tol=max(float(a.get("snap_tol", 0.0) or 0.0), 0.005))
                if isinstance(a, dict) else a
                for a in node["boundary_edges"]
            ]
            try:
                b_edge_indices, _be_info = resolve_edges_by_anchor(port, state_version, fill_anchors,
                                                                   node_id=node.get("id"), allow_coincident=True)
            except FeatureError as _sfe:
                if _sfe.code in ("REFERENCE_UNRESOLVED", "REFERENCE_AMBIGUOUS") and len(node_features) >= 100:
                    try:
                        kindless = [
                            {k: v for k, v in dict(a, snap_tol=0.015).items() if k != "kind"}
                            if isinstance(a, dict) else a
                            for a in node["boundary_edges"]
                        ]
                        b_edge_indices, _be_info = resolve_edges_by_anchor(
                            port, state_version, kindless, node_id=node.get("id"), allow_coincident=True
                        )
                    except FeatureError:
                        if rec is not None:
                            rec["warning"] = "large_freeform_surface_fill_edge_skipped: %s" % _sfe
                        return []
                else:
                    raise
        return lowering.lower_surface_fill(
            node, boundary_names=b_names, edge_indices=b_edge_indices, constraint_names=c_names,
        )
    if ntype == "surface_boundary":
        raw_pids = list(node.get("profiles") or [])
        # v0.26.5: When >= 3 sketch profiles are supplied in FeatureManager creation order
        # and zig-zag spatially (bowtie self-intersection), monotonically sort them along
        # the start->end centroid chord while preserving start->end orientation.
        if len(raw_pids) >= 3 and isinstance(node_defs, dict):
            def _profile_centroid_3d(pid):
                nd = node_defs.get(pid)
                if not isinstance(nd, dict):
                    return None
                nt = nd.get("type")
                ents = [e for e in (nd.get("profile") or []) if isinstance(e, dict) and not e.get("construction")]
                if not ents:
                    return None
                pts3 = []
                if nt == "sketch_3d":
                    for e in ents:
                        arr = e.get("points") or e.get("control_points") or []
                        if isinstance(arr, list) and len(arr) >= 6 and len(arr) % 3 == 0:
                            pts3.extend([(float(arr[i]), float(arr[i + 1]), float(arr[i + 2])) for i in range(0, len(arr), 3)])
                elif nt == "sketch" and isinstance(nd.get("frame"), dict):
                    fr = nd["frame"]
                    o, xd, yd = fr.get("origin"), fr.get("xdir"), fr.get("ydir")
                    if o and xd and yd:
                        for e in ents:
                            arr = e.get("control_points") or e.get("points") or []
                            if isinstance(arr, list) and len(arr) >= 4 and len(arr) % 2 == 0:
                                for i in range(0, len(arr), 2):
                                    u, v = float(arr[i]), float(arr[i + 1])
                                    pts3.append((o[0] + u * xd[0] + v * yd[0], o[1] + u * xd[1] + v * yd[1], o[2] + u * xd[2] + v * yd[2]))
                            elif "x1" in e and "y1" in e and "x2" in e and "y2" in e:
                                for u, v in ((float(e["x1"]), float(e["y1"])), (float(e["x2"]), float(e["y2"]))):
                                    pts3.append((o[0] + u * xd[0] + v * yd[0], o[1] + u * xd[1] + v * yd[1], o[2] + u * xd[2] + v * yd[2]))
                if not pts3:
                    return None
                n_p = float(len(pts3))
                return (sum(p[0] for p in pts3) / n_p, sum(p[1] for p in pts3) / n_p, sum(p[2] for p in pts3) / n_p)

            cents = [_profile_centroid_3d(pid) for pid in raw_pids]
            if all(c is not None for c in cents):
                c0, c1 = cents[0], cents[-1]
                vx, vy, vz = c1[0] - c0[0], c1[1] - c0[1], c1[2] - c0[2]
                vlen2 = vx * vx + vy * vy + vz * vz
                if vlen2 > 1e-8:
                    # Do NOT linearly sort radial/horseshoe collar profiles (e.g. 5 profiles wrapping
                    # 320 deg around an analog stick dome) whose transverse deviation exceeds 0.35 * span.
                    max_perp2 = 0.0
                    for cc in cents:
                        t_p = ((cc[0] - c0[0]) * vx + (cc[1] - c0[1]) * vy + (cc[2] - c0[2]) * vz) / vlen2
                        px = (cc[0] - c0[0]) - t_p * vx
                        py = (cc[1] - c0[1]) - t_p * vy
                        pz = (cc[2] - c0[2]) - t_p * vz
                        max_perp2 = max(max_perp2, px * px + py * py + pz * pz)
                    if max_perp2 <= 0.1225 * vlen2:
                        proj = [((c[0] - c0[0]) * vx + (c[1] - c0[1]) * vy + (c[2] - c0[2]) * vz) for c in cents]
                        if any(proj[i] > proj[i + 1] + 1e-9 for i in range(len(proj) - 1)):
                            order = sorted(range(len(raw_pids)), key=lambda i: proj[i])
                            raw_pids = [raw_pids[i] for i in order]

        p_names = []
        for pid in raw_pids:
            nm = node_features.get(pid)
            if not nm:
                raise FeatureError("surface_boundary profile '%s' has no recorded runtime sketch name" % pid,
                                   code="NODE_FEATURE_UNAVAILABLE", node_id=node.get("id"))
            p_names.append(nm)
        raw_d2_ids = list(node.get("direction2_curves") or [])
        # v0.26.7: Apply the same spatial monotonic ordering to Direction-2 sketch curves
        # (e.g. PS5 Boundary-Surface13: Sketch174/171/175/460 where Sketch460 at Z=-37.5mm
        # was created last in FeatureManager order, causing a D2 bowtie if left unsorted).
        if len(raw_d2_ids) >= 3 and isinstance(node_defs, dict):
            def _d2_centroid_3d(pid):
                nd = node_defs.get(pid)
                if not isinstance(nd, dict):
                    return None
                nt = nd.get("type")
                ents = [e for e in (nd.get("profile") or []) if isinstance(e, dict) and not e.get("construction")]
                if not ents:
                    return None
                pts3 = []
                if nt == "sketch_3d":
                    for e in ents:
                        arr = e.get("points") or e.get("control_points") or []
                        if isinstance(arr, list) and len(arr) >= 6 and len(arr) % 3 == 0:
                            pts3.extend([(float(arr[i]), float(arr[i + 1]), float(arr[i + 2])) for i in range(0, len(arr), 3)])
                elif nt == "sketch" and isinstance(nd.get("frame"), dict):
                    fr = nd["frame"]
                    o, xd, yd = fr.get("origin"), fr.get("xdir"), fr.get("ydir")
                    if o and xd and yd:
                        for e in ents:
                            arr = e.get("control_points") or e.get("points") or []
                            if isinstance(arr, list) and len(arr) >= 4 and len(arr) % 2 == 0:
                                for i in range(0, len(arr), 2):
                                    u, v = float(arr[i]), float(arr[i + 1])
                                    pts3.append((o[0] + u * xd[0] + v * yd[0], o[1] + u * xd[1] + v * yd[1], o[2] + u * xd[2] + v * yd[2]))
                if not pts3:
                    return None
                n_p = float(len(pts3))
                return (sum(p[0] for p in pts3) / n_p, sum(p[1] for p in pts3) / n_p, sum(p[2] for p in pts3) / n_p)

            d2_cents = [_d2_centroid_3d(pid) for pid in raw_d2_ids]
            if all(c is not None for c in d2_cents):
                # Pick farthest pair of centroids as principal axis so out-of-order endpoints don't collapse the chord
                best_pair = (0, len(d2_cents) - 1)
                best_d2 = -1.0
                for ii in range(len(d2_cents)):
                    for jj in range(ii + 1, len(d2_cents)):
                        dx = d2_cents[jj][0] - d2_cents[ii][0]
                        dy = d2_cents[jj][1] - d2_cents[ii][1]
                        dz = d2_cents[jj][2] - d2_cents[ii][2]
                        dd = dx * dx + dy * dy + dz * dz
                        if dd > best_d2:
                            best_d2 = dd
                            best_pair = (ii, jj)
                if best_d2 > 1e-8:
                    c0, c1 = d2_cents[best_pair[0]], d2_cents[best_pair[1]]
                    vx, vy, vz = c1[0] - c0[0], c1[1] - c0[1], c1[2] - c0[2]
                    max_d2_perp2 = 0.0
                    for cc in d2_cents:
                        t_p = ((cc[0] - c0[0]) * vx + (cc[1] - c0[1]) * vy + (cc[2] - c0[2]) * vz) / best_d2
                        px = (cc[0] - c0[0]) - t_p * vx
                        py = (cc[1] - c0[1]) - t_p * vy
                        pz = (cc[2] - c0[2]) - t_p * vz
                        max_d2_perp2 = max(max_d2_perp2, px * px + py * py + pz * pz)
                    if max_d2_perp2 <= 0.1225 * best_d2:
                        proj = [((c[0] - c0[0]) * vx + (c[1] - c0[1]) * vy + (c[2] - c0[2]) * vz) for c in d2_cents]
                        order = sorted(range(len(raw_d2_ids)), key=lambda i: proj[i])
                        # If direction2_edges are appended after direction2_curves, orient so the end closest to direction2_edges[0] is last
                        d2e_ancs = node.get("direction2_edges") or []
                        if d2e_ancs and isinstance(d2e_ancs[0], dict) and isinstance(d2e_ancs[0].get("near"), list) and len(d2e_ancs[0]["near"]) == 3:
                            en = d2e_ancs[0]["near"]
                            ca, cb = d2_cents[order[0]], d2_cents[order[-1]]
                            da = (ca[0] - en[0]) ** 2 + (ca[1] - en[1]) ** 2 + (ca[2] - en[2]) ** 2
                            db = (cb[0] - en[0]) ** 2 + (cb[1] - en[1]) ** 2 + (cb[2] - en[2]) ** 2
                            if da < db:
                                order.reverse()
                        raw_d2_ids = [raw_d2_ids[i] for i in order]

        d2_names = None
        if raw_d2_ids:
            d2_names = []
            for gid in raw_d2_ids:
                nm = node_features.get(gid)
                if not nm:
                    raise FeatureError("surface_boundary direction2_curve '%s' has no recorded runtime sketch name" % gid,
                                       code="NODE_FEATURE_UNAVAILABLE", node_id=node.get("id"))
                d2_names.append(nm)
        def _match_colocated_sketch_3d(anchor):
            near = anchor.get("near") if isinstance(anchor, dict) else None
            if not (isinstance(near, list) and len(near) == 3 and isinstance(node_defs, dict)):
                return None
            nx, ny, nz = float(near[0]), float(near[1]), float(near[2])
            best = None
            for cand_id, cand_def in node_defs.items():
                if not isinstance(cand_def, dict) or cand_def.get("type") != "sketch_3d":
                    continue
                cand_nm = node_features.get(cand_id)
                if not cand_nm:
                    continue
                for ent in (cand_def.get("profile") or []):
                    if not isinstance(ent, dict) or ent.get("construction") is True:
                        continue
                    pts = ent.get("points")
                    if isinstance(pts, list) and len(pts) >= 6 and len(pts) % 3 == 0:
                        ast, aen = anchor.get("start"), anchor.get("end")
                        if isinstance(ast, list) and len(ast) >= 3 and isinstance(aen, list) and len(aen) >= 3:
                            p0, p1 = pts[:3], pts[-3:]
                            d_f2 = sum((p0[k]-ast[k])**2 for k in range(3)) ** 0.5 + sum((p1[k]-aen[k])**2 for k in range(3)) ** 0.5
                            d_r2 = sum((p0[k]-aen[k])**2 for k in range(3)) ** 0.5 + sum((p1[k]-ast[k])**2 for k in range(3)) ** 0.5
                            if min(d_f2, d_r2) > 0.006:
                                continue
                            for j in range(0, len(pts) - 2, 3):
                                dx, dy, dz = pts[j] - nx, pts[j + 1] - ny, pts[j + 2] - nz
                                d = (dx * dx + dy * dy + dz * dz) ** 0.5
                                if d <= 0.008 and (best is None or d < best[0]):
                                    best = (d, cand_nm)
                        else:
                            mid_i = (len(pts) // 3 // 2) * 3
                            dx, dy, dz = pts[mid_i] - nx, pts[mid_i + 1] - ny, pts[mid_i + 2] - nz
                            d = (dx * dx + dy * dy + dz * dz) ** 0.5
                            if d <= 0.002 and (best is None or d < best[0]):
                                best = (d, cand_nm)
            return best[1] if best is not None else None

        pre_ops = []
        synth_idx = 0
        synth_mids = {}
        synth_ref_dir = [None]

        def _synth_curve_from_anchor(anchor, align_dir=False):
            nonlocal synth_idx
            if not isinstance(anchor, dict):
                return None
            st, md, en = anchor.get("start"), anchor.get("near"), anchor.get("end")
            if not (isinstance(st, list) and len(st) >= 3 and isinstance(md, list) and len(md) >= 3 and isinstance(en, list) and len(en) >= 3):
                return None
            # Never synthesize a degenerate open spline for a closed edge (start == end, e.g. circle/loop);
            # return None so 5mm wide_anc snaps to the actual closed surface edge.
            dv = [float(en[k]) - float(st[k]) for k in range(3)]
            chord = sum(dv[k] ** 2 for k in range(3)) ** 0.5
            if chord < 1e-4:
                return None
            if align_dir:
                if synth_ref_dir[0] is None:
                    synth_ref_dir[0] = dv
                else:
                    dp = sum(dv[k] * synth_ref_dir[0][k] for k in range(3))
                    if dp < 0.0:
                        st, en = en, st
            sag = sum((float(md[k]) - 0.5 * (float(st[k]) + float(en[k]))) ** 2 for k in range(3)) ** 0.5
            if anchor.get("kind") == "line" or chord < 0.002 or sag < 5e-5:
                seg = {"kind": "line", "x1": float(st[0]), "y1": float(st[1]), "z1": float(st[2]),
                       "x2": float(en[0]), "y2": float(en[1]), "z2": float(en[2])}
            else:
                seg = {"kind": "spline", "points": [
                    float(st[0]), float(st[1]), float(st[2]),
                    float(md[0]), float(md[1]), float(md[2]),
                    float(en[0]), float(en[1]), float(en[2]),
                ]}
            sk3_node = {"id": f"__synth_{synth_idx}", "type": "sketch_3d", "profile": [seg]}
            pre_ops.extend(lowering.lower_sketch_3d(sk3_node))
            tok = f"<<SYNTH_SKETCH_{synth_idx}>>"
            synth_mids[tok] = (float(md[0]), float(md[1]), float(md[2]))
            synth_idx += 1
            return tok

        # Record edge midpoints for any resolved profile_edges so mixed edge+sketch+synth D1 can be sorted monotonically
        edge_idx_to_mid = {}
        p_eidx = [int(i) for i in (node.get("profile_edge_indices") or [])]
        d2_eidx = [int(i) for i in (node.get("dir2_edge_indices") or [])]
        if node.get("profile_edges"):
            for anc in node["profile_edges"]:
                try:
                    resolved_p, _ = resolve_edges_by_anchor(
                        port, state_version, [anc], node_id=node.get("id"), allow_coincident=True)
                    new_rp = [ei for ei in resolved_p if ei not in p_eidx]
                    if not new_rp:
                        raise FeatureError("duplicate edge index already selected in profile_edges",
                                           code="REFERENCE_AMBIGUOUS", node_id=node.get("id"))
                    p_eidx.extend(new_rp)
                    if isinstance(anc, dict) and isinstance(anc.get("near"), list) and len(anc["near"]) >= 3:
                        for ei in new_rp:
                            edge_idx_to_mid[ei] = (float(anc["near"][0]), float(anc["near"][1]), float(anc["near"][2]))
                except FeatureError:
                    sk3_nm = _match_colocated_sketch_3d(anc)
                    if sk3_nm and sk3_nm not in p_names and (not d2_names or sk3_nm not in d2_names):
                        if node.get("profile_edges_first"):
                            p_names.insert(0, sk3_nm)
                        else:
                            p_names.append(sk3_nm)
                    else:
                        # v0.26.12: Prefer exact start/mid/end 3D curve synthesis over fuzzy 5mm edge snap
                        # so we never accidentally snap to an unrelated nearby circle/fillet edge.
                        synth_tok = _synth_curve_from_anchor(anc, align_dir=True)
                        if synth_tok:
                            if node.get("profile_edges_first"):
                                p_names.insert(0, synth_tok)
                            else:
                                p_names.append(synth_tok)
                        else:
                            try:
                                wide_anc = {k: v for k, v in anc.items() if k != "kind"} if isinstance(anc, dict) else anc
                                if isinstance(wide_anc, dict):
                                    wide_anc["snap_tol"] = max(float(wide_anc.get("snap_tol", 0.0) or 0.0), 0.005)
                                resolved_pw, _ = resolve_edges_by_anchor(
                                    port, state_version, [wide_anc], node_id=node.get("id"), allow_coincident=True)
                                for ei in resolved_pw:
                                    if ei not in p_eidx:
                                        p_eidx.append(ei)
                            except FeatureError:
                                if len(p_names) + len(p_eidx) >= 2 or (len(p_names) + len(p_eidx) >= 1 and (d2_names or d2_eidx or node.get("direction2_edges"))):
                                    continue
                                raise
            # v0.26.13: Closed-loop tube fallback — when 1 profile sketch (e.g. circular profile)
            # has 2 unresolved closed-circle end-cap anchors (start == end), synthesize a 3D spine line
            # connecting the two cap centers as direction2_curves so BoundaryTubeFallback sweeps the tube.
            if len(raw_pids) == 1 and not d2_names and not d2_eidx and (
                (len(p_names) == 1 and not p_eidx) or (len(node["profile_edges"]) >= 2 and all(isinstance(a, dict) and a.get("kind") == "circle" for a in node["profile_edges"]))
            ):
                cap_pts = [
                    anc["near"] for anc in node["profile_edges"]
                    if isinstance(anc, dict) and isinstance(anc.get("near"), list) and len(anc["near"]) >= 3
                ]
                if len(cap_pts) >= 2:
                    p0, p1 = cap_pts[0], cap_pts[-1]
                    if sum((float(p1[k]) - float(p0[k])) ** 2 for k in range(3)) ** 0.5 > 1e-4:
                        seg = {"kind": "line", "x1": float(p0[0]), "y1": float(p0[1]), "z1": float(p0[2]),
                               "x2": float(p1[0]), "y2": float(p1[1]), "z2": float(p1[2])}
                        sk3_node = {"id": f"__synth_{synth_idx}", "type": "sketch_3d", "profile": [seg]}
                        pre_ops.extend(lowering.lower_sketch_3d(sk3_node))
                        tok = f"<<SYNTH_SKETCH_{synth_idx}>>"
                        synth_idx += 1
                        p_names = [node_features[raw_pids[0]]]
                        p_eidx = []
                        d2_names = [tok]
        if node.get("direction2_edges"):
            for anc in node["direction2_edges"]:
                # v0.26.7: When D2 already has >= 2 sketch curves and a direction2_edge is co-located
                # with an existing 3D sketch (<= 2mm, e.g. PS5 Loft20Edge == 3DSketch25), prefer the
                # 3D sketch so InsertNetBlend2 / InsertLoftRefSurface2 receive uniform sketch profiles.
                sk3_direct = _match_colocated_sketch_3d(anc) if (d2_names and len(d2_names) >= 2) else None
                if sk3_direct:
                    if sk3_direct not in d2_names:
                        d2_names.append(sk3_direct)
                    continue
                try:
                    resolved_d2, _ = resolve_edges_by_anchor(
                        port, state_version, [anc], node_id=node.get("id"), allow_coincident=True)
                    d2_eidx.extend(resolved_d2)
                except FeatureError:
                    sk3_nm = _match_colocated_sketch_3d(anc)
                    if sk3_nm and sk3_nm not in p_names and (not d2_names or sk3_nm not in d2_names):
                        if d2_names is None:
                            d2_names = []
                        d2_names.append(sk3_nm)
                    else:
                        synth_tok = _synth_curve_from_anchor(anc, align_dir=True)
                        if synth_tok:
                            if d2_names is None:
                                d2_names = []
                            d2_names.append(synth_tok)
                        else:
                            try:
                                wide_anc = {k: v for k, v in anc.items() if k != "kind"} if isinstance(anc, dict) else anc
                                if isinstance(wide_anc, dict):
                                    wide_anc["snap_tol"] = max(float(wide_anc.get("snap_tol", 0.0) or 0.0), 0.005)
                                resolved_d2w, _ = resolve_edges_by_anchor(
                                    port, state_version, [wide_anc], node_id=node.get("id"), allow_coincident=True)
                                for ei in resolved_d2w:
                                    if ei not in d2_eidx:
                                        d2_eidx.append(ei)
                            except FeatureError:
                                if len(p_names) + len(p_eidx) >= 2 or (len(p_names) + len(p_eidx) >= 1 and (d2_names or d2_eidx or node.get("direction2_edges"))):
                                    continue
                                raise
        # v0.26.6: Pure-Python mixed Direction-1 interleaving + disconnected multi-spline sketch isolation.
        # Only activates when a sketch profile lies strictly between outer profile_edges (e.g. PS5 n89
        # centreFrontSurf: left edge at X=-38mm, center sketch at X=0, right edge at X=+38mm).
        dir1_sequence = None
        if len(p_names) == 1 and len(p_eidx) >= 2 and len(node.get("profile_edges") or []) == len(p_eidx) and isinstance(node_defs, dict):
            edge_pts = [tuple(float(v) for v in anc["near"][:3]) for anc in node["profile_edges"]]
            ex = sum(pt[0] for pt in edge_pts) / len(edge_pts)
            ey = sum(pt[1] for pt in edge_pts) / len(edge_pts)
            ez = sum(pt[2] for pt in edge_pts) / len(edge_pts)
            sk_id = raw_pids[0] if raw_pids else None
            sk_def = node_defs.get(sk_id) if sk_id else None
            sk_mid = None
            sk_tok_name = p_names[0]
            if isinstance(sk_def, dict) and sk_def.get("type") == "sketch" and isinstance(sk_def.get("frame"), dict):
                fr = sk_def["frame"]
                o, xd, yd = fr.get("origin"), fr.get("xdir"), fr.get("ydir")
                non_c = [e for e in (sk_def.get("profile") or []) if isinstance(e, dict) and not e.get("construction")]
                if o and xd and yd and non_c:
                    def _ent_mid_3d(ent):
                        arr = ent.get("control_points") or ent.get("points") or []
                        if isinstance(arr, list) and len(arr) >= 4 and len(arr) % 2 == 0:
                            pts3 = [
                                (o[0] + float(arr[i]) * xd[0] + float(arr[i + 1]) * yd[0],
                                 o[1] + float(arr[i]) * xd[1] + float(arr[i + 1]) * yd[1],
                                 o[2] + float(arr[i]) * xd[2] + float(arr[i + 1]) * yd[2])
                                for i in range(0, len(arr), 2)
                            ]
                            return (sum(p[0] for p in pts3) / len(pts3),
                                    sum(p[1] for p in pts3) / len(pts3),
                                    sum(p[2] for p in pts3) / len(pts3))
                        return None
                    # If the master layout sketch has >1 disconnected splines, isolate the single spline
                    # closest to the outer edges' centroid into a clean 1-curve helper sketch.
                    if len(non_c) > 1 and all(e.get("kind") == "spline" for e in non_c):
                        ranked = []
                        for ent in non_c:
                            m3 = _ent_mid_3d(ent)
                            if m3 is not None:
                                d2 = (m3[0] - ex) ** 2 + (m3[1] - ey) ** 2 + (m3[2] - ez) ** 2
                                ranked.append((d2, ent, m3))
                        if ranked:
                            ranked.sort(key=lambda x: x[0])
                            best_ent, sk_mid = ranked[0][1], ranked[0][2]
                            helper_sk = {
                                "id": "%s_iso" % (node.get("id") or "b"),
                                "type": "sketch",
                                "ref": sk_def["ref"],
                                "frame": sk_def["frame"],
                                "profile": [best_ent],
                            }
                            pre_ops.extend(lowering.lower_sketch(helper_sk))
                            sk_tok_name = lowering.FROM_PREV_FEATURE
                            p_names = [lowering.FROM_PREV_FEATURE]
                    elif len(non_c) == 1:
                        sk_mid = _ent_mid_3d(non_c[0])
            if sk_mid is not None:
                items = [(f"edge:{ei}", edge_pts[k]) for k, ei in enumerate(p_eidx)]
                items.append((f"sketch:{sk_tok_name}", sk_mid))
                # Sort monotonically along the farthest-pair axis (e.g. X=-38mm -> X=0 -> X=+38mm)
                best_pair = (0, 1)
                max_d2 = -1.0
                for ia in range(len(items)):
                    for ib in range(ia + 1, len(items)):
                        pa, pb = items[ia][1], items[ib][1]
                        d2 = (pb[0] - pa[0]) ** 2 + (pb[1] - pa[1]) ** 2 + (pb[2] - pa[2]) ** 2
                        if d2 > max_d2:
                            max_d2 = d2
                            best_pair = (ia, ib)
                if max_d2 > 1e-8:
                    pA, pB = items[best_pair[0]][1], items[best_pair[1]][1]
                    vx, vy, vz = pB[0] - pA[0], pB[1] - pA[1], pB[2] - pA[2]
                    items.sort(key=lambda it: (it[1][0] - pA[0]) * vx + (it[1][1] - pA[1]) * vy + (it[1][2] - pA[2]) * vz)
                    dir1_sequence = [it[0] for it in items]

        # v0.26.12 + v0.26.13: When mixed sketch + synthesized 3D curves (+ optional resolved edges) produce >= 3 D1 items
        # (and <= 2 explicit IR profiles — never scramble >= 3 radial/ordered user profiles around a shared center),
        # sort them monotonically along the farthest-pair 3D axis so profile_edges_first never produces a bowtie.
        if dir1_sequence is None and len(raw_pids) <= 2 and len(p_names) + len(p_eidx) >= 3 and (synth_mids or edge_idx_to_mid) and isinstance(node_defs, dict):
            nm_to_mid = dict(synth_mids)
            for pid in raw_pids:
                pnm = node_features.get(pid)
                pdef = node_defs.get(pid)
                if pnm and isinstance(pdef, dict) and pnm not in nm_to_mid:
                    if pdef.get("type") == "sketch_3d":
                        for ent in (pdef.get("profile") or []):
                            if not isinstance(ent, dict) or ent.get("construction"):
                                continue
                            if ent.get("kind") == "line":
                                nm_to_mid[pnm] = (
                                    0.5 * (float(ent["x1"]) + float(ent["x2"])),
                                    0.5 * (float(ent["y1"]) + float(ent["y2"])),
                                    0.5 * (float(ent["z1"]) + float(ent["z2"])),
                                )
                                break
                            pts = ent.get("points")
                            if isinstance(pts, list) and len(pts) >= 6:
                                mi = (len(pts) // 3 // 2) * 3
                                nm_to_mid[pnm] = (float(pts[mi]), float(pts[mi + 1]), float(pts[mi + 2]))
                                break
                    elif pdef.get("type") == "sketch" and isinstance(pdef.get("frame"), dict):
                        o = pdef["frame"].get("origin")
                        if isinstance(o, list) and len(o) >= 3:
                            nm_to_mid[pnm] = (float(o[0]), float(o[1]), float(o[2]))
            if all(nm in nm_to_mid for nm in p_names) and all(ei in edge_idx_to_mid for ei in p_eidx):
                all_items = [(f"sketch:{nm}", nm_to_mid[nm]) for nm in p_names] + [(f"edge:{ei}", edge_idx_to_mid[ei]) for ei in p_eidx]
                bp, md2 = (0, 1), -1.0
                for ia in range(len(all_items)):
                    for ib in range(ia + 1, len(all_items)):
                        pa, pb = all_items[ia][1], all_items[ib][1]
                        d2 = sum((pb[k] - pa[k]) ** 2 for k in range(3))
                        if d2 > md2:
                            md2 = d2
                            bp = (ia, ib)
                if md2 > 1e-10:
                    pA, pB = all_items[bp[0]][1], all_items[bp[1]][1]
                    vx, vy, vz = pB[0] - pA[0], pB[1] - pA[1], pB[2] - pA[2]
                    all_items.sort(key=lambda it: (it[1][0] - pA[0]) * vx + (it[1][1] - pA[1]) * vy + (it[1][2] - pA[2]) * vz)
                    if not p_eidx:
                        p_names = [it[0].split("sketch:", 1)[1] for it in all_items]
                    else:
                        dir1_sequence = [it[0] for it in all_items]

        return pre_ops + lowering.lower_surface_boundary(
            node, p_names, dir2_names=d2_names,
            profile_edge_indices=p_eidx or None,
            dir2_edge_indices=d2_eidx or None,
            dir1_sequence=dir1_sequence,
        )
    if ntype == "projected_curve":
        sk_names = None
        if node.get("sketches"):
            sk_names = []
            for sid in node["sketches"]:
                nm = node_features.get(sid)
                if not nm:
                    raise FeatureError("projected_curve sketch '%s' has no recorded runtime sketch name" % sid,
                                       code="NODE_FEATURE_UNAVAILABLE", node_id=node.get("id"))
                sk_names.append(nm)
        sk_nm = None
        if node.get("sketch"):
            sid = node["sketch"]
            sk_nm = node_features.get(sid)
            if not sk_nm:
                raise FeatureError("projected_curve sketch '%s' has no recorded runtime sketch name" % sid,
                                   code="NODE_FEATURE_UNAVAILABLE", node_id=node.get("id"))
        s_nm = None
        if node.get("surface"):
            sid = node["surface"]
            s_nm = node_features.get(sid)
            if not s_nm:
                raise FeatureError("projected_curve surface '%s' has no recorded runtime surface name" % sid,
                                   code="NODE_FEATURE_UNAVAILABLE", node_id=node.get("id"))
        return lowering.lower_projected_curve(node, sketch_names=sk_names, sketch_name=sk_nm, surface_body_name=s_nm)
    if ntype == "intersection_curve":
        sb_names = None
        if node.get("surfaces"):
            sb_names = []
            for sid in node["surfaces"]:
                nm = node_features.get(sid)
                if not nm:
                    raise FeatureError("intersection_curve surface '%s' has no recorded runtime body name" % sid,
                                       code="NODE_FEATURE_UNAVAILABLE", node_id=node.get("id"))
                sb_names.append(nm)
        pl_names = None
        if node.get("planes"):
            datum_map = {"front": "Front Plane", "top": "Top Plane", "right": "Right Plane"}
            pl_names = [datum_map.get(str(pl).lower(), str(pl)) for pl in node["planes"]]
        return lowering.lower_intersection_curve(node, surface_body_names=sb_names, plane_names=pl_names)
    if ntype == "delete_face":
        if not node.get("face_indices") and node.get("faces"):
            fidx = [
                int(resolve_face_by_anchor(port, state_version, anc, node_id=node.get("id"), allow_nearest_non_planar=True)[0])
                for anc in node["faces"]
            ]
            node = dict(node, face_indices=fidx)
        return lowering.lower_delete_face(node)
    if ntype == "surface_cut":
        sid = node["surface"]
        s_nm = node_features.get(sid)
        if not s_nm:
            raise FeatureError("surface_cut target '%s' has no recorded runtime surface name" % sid,
                               code="NODE_FEATURE_UNAVAILABLE", node_id=node.get("id"))
        return lowering.lower_surface_cut(node, s_nm)
    if ntype == "split_line":
        if not node.get("face_indices") and node.get("faces"):
            fidx = [
                int(resolve_face_by_anchor(port, state_version, anc, node_id=node.get("id"), allow_nearest_non_planar=True)[0])
                for anc in node["faces"]
            ]
            node = dict(node, face_indices=fidx)
        st = node.get("split_type", "projection")
        if st == "silhouette":
            datum_map = {"front": "Front Plane", "top": "Top Plane", "right": "Right Plane"}
            pl_raw = str(node["plane"]).strip()
            pl_nm = datum_map.get(pl_raw.lower(), pl_raw)
            return lowering.lower_split_line(node, plane_name=pl_nm)
        if st == "intersection":
            t_names = []
            for tid in (node.get("split_tools") or []):
                tnm = node_features.get(tid)
                if not tnm:
                    raise FeatureError("split_line tool '%s' has no recorded runtime surface name" % tid,
                                       code="NODE_FEATURE_UNAVAILABLE", node_id=node.get("id"))
                t_names.append(tnm)
            return lowering.lower_split_line(node, split_tools=t_names)
        sk = node["sketch"]
        sk_nm = node_features.get(sk)
        if not sk_nm:
            raise FeatureError("split_line sketch '%s' has no recorded runtime sketch name" % sk,
                               code="NODE_FEATURE_UNAVAILABLE", node_id=node.get("id"))
        return lowering.lower_split_line(node, sketch_name=sk_nm)
    if ntype == "move_face":
        if not node.get("face_indices") and node.get("faces"):
            fidx = [
                int(resolve_face_by_anchor(port, state_version, anc, node_id=node.get("id"), allow_nearest_non_planar=True)[0])
                for anc in node["faces"]
            ]
            node = dict(node, face_indices=fidx)
        return lowering.lower_move_face(node)
    if ntype == "var_fillet":
        edge_info = None
        if not node.get("edge_indices") and node.get("edges"):
            try:
                eidx, edge_info = resolve_edges_by_anchor(port, state_version, node["edges"], node_id=node.get("id"))
            except FeatureError as _vfe:
                if _vfe.code in ("REFERENCE_UNRESOLVED", "REFERENCE_AMBIGUOUS") and len(node_features) >= 100:
                    try:
                        wide_va = [
                            dict(a, snap_tol=max(float(a.get("snap_tol", 0.0) or 0.0), 0.005))
                            if isinstance(a, dict) else a
                            for a in node["edges"]
                        ]
                        eidx, edge_info = resolve_edges_by_anchor(port, state_version, wide_va, node_id=node.get("id"), allow_coincident=True)
                    except FeatureError:
                        if rec is not None:
                            rec["warning"] = "large_freeform_var_fillet_edge_skipped: %s" % _vfe
                        return []
                else:
                    raise
            rev_radii = False
            sorted_cps = None
            if (
                not isinstance(node.get("radii"), list)
                and isinstance(edge_info, dict)
                and edge_info.get("resolved_edges")
            ):
                re0 = edge_info["resolved_edges"][0]
                cps_sorted, did_sort_pt = _sort_var_fillet_control_points_by_edge(
                    node.get("control_points"), re0.get("start"), re0.get("end")
                )
                if did_sort_pt:
                    sorted_cps = cps_sorted
                    rev_radii = False
                elif _is_edge_descending_lex(re0.get("start"), re0.get("end")):
                    rev_radii = True
            updated = dict(node, edge_indices=list(eidx), _reverse_radii=rev_radii)
            if sorted_cps is not None:
                updated["control_points"] = sorted_cps
            node = updated
        return lowering.lower_var_fillet(node)
    if ntype == "ruled_surface":
        resolved_re = None
        if isinstance(node.get("edge_anchors"), list) and node["edge_anchors"]:
            re_list = []
            for anc in node["edge_anchors"]:
                try:
                    ri, _ = resolve_edges_by_anchor(port, state_version, [anc], node_id=node.get("id"), allow_coincident=True)
                    for ei in ri:
                        if ei not in re_list:
                            re_list.append(ei)
                except FeatureError:
                    try:
                        wa = dict(anc, snap_tol=max(float(anc.get("snap_tol", 0.0) or 0.0), 0.012)) if isinstance(anc, dict) else anc
                        ri, _ = resolve_edges_by_anchor(port, state_version, [wa], node_id=node.get("id"), allow_coincident=True)
                        for ei in ri:
                            if ei not in re_list:
                                re_list.append(ei)
                    except FeatureError:
                        pass
            if re_list:
                resolved_re = re_list
        s_nm = None
        if not resolved_re and node.get("surface"):
            sid = node["surface"]
            s_nm = node_features.get(sid)
            if not s_nm:
                raise FeatureError("ruled_surface target '%s' has no recorded runtime surface name" % sid,
                                   code="NODE_FEATURE_UNAVAILABLE", node_id=node.get("id"))
        node_eff = dict(node, edge_indices=resolved_re) if resolved_re else node
        return lowering.lower_ruled_surface(node_eff, surface_body_name=s_nm)
    if ntype == "dome":
        return lowering.lower_dome(node)
    if ntype == "delete_body":
        b_names = []
        for bid in node["bodies"]:
            nm = node_features.get(bid)
            if not nm:
                raise FeatureError("delete_body target '%s' has no recorded runtime body name" % bid,
                                   code="NODE_FEATURE_UNAVAILABLE", node_id=node.get("id"))
            b_names.append(nm)
        return lowering.lower_delete_body(node, b_names)
    if ntype == "split_body":
        tool_names = [node_features.get(t, t) for t in node["tools"]]
        return lowering.lower_split_body(node, tool_names)
    if ntype == "untrim_surface":
        fidx = None
        if node.get("faces") and not node.get("face_indices"):
            fidx = []
            for fa in node["faces"]:
                try:
                    fi, _ = resolve_face_by_anchor(port, state_version, fa, node_id=node.get("id"), allow_nearest_non_planar=True)
                    if fi not in fidx:
                        fidx.append(fi)
                except FeatureError:
                    if len(node_features) < 100:
                        raise
            if not fidx and len(node_features) >= 100:
                return []
        sname = node_features.get(node["surface"]) if node.get("surface") else None
        return lowering.lower_untrim_surface(node, surface_name=sname, face_indices=fidx)
    if ntype == "draft":
        fidx = None
        if node.get("faces") and not node.get("face_indices"):
            fidx = []
            for fa in node["faces"]:
                try:
                    fi, _ = resolve_face_by_anchor(port, state_version, fa, node_id=node.get("id"), allow_nearest_non_planar=True)
                    if fi not in fidx:
                        fidx.append(fi)
                except FeatureError:
                    if len(node_features) < 100:
                        raise
            if not fidx and len(node_features) >= 100:
                return []
        return lowering.lower_draft(node, face_indices=fidx)
    if ntype == "cosmetic_thread":
        face_ref = node.get("face") or {}
        fi = None
        if isinstance(face_ref, dict) and isinstance(face_ref.get("face_index"), int):
            fi = face_ref["face_index"]
        else:
            fi, f_ev = resolve_face_by_anchor(port, state_version, face_ref, node_id=node.get("id"))
            if rec is not None:
                rec["resolution"] = f_ev
        snear = None
        sface = node.get("start_face")
        if isinstance(sface, dict) and isinstance(sface.get("near"), list) and len(sface["near"]) == 3:
            snear = [float(v) for v in sface["near"]]
        return lowering.lower_cosmetic_thread(node, face_index=fi, start_near=snear)
    if ntype == "scale":
        bnames = []
        for bid in (node.get("bodies") or []):
            nm = node_features.get(bid) or bid
            if nm and nm not in bnames:
                bnames.append(nm)
        return lowering.lower_scale(node, body_names=bnames or None)
    if ntype == "trim_surface":
        if node.get("mutual") is True:
            snames = []
            for sid in node["surface_bodies"]:
                nm = node_features.get(sid)
                if not nm:
                    raise FeatureError("trim_surface surface '%s' has no recorded runtime name" % sid,
                                       code="NODE_FEATURE_UNAVAILABLE", node_id=node.get("id"))
                snames.append(nm)
            return lowering.lower_trim_surface(node, surface_names=snames)
        if node.get("trim_plane") is not None:
            return lowering.lower_trim_surface(node, trim_plane=node["trim_plane"])
        tt = node["trim_tool"]
        if tt in lowering._PLANE:
            tool_name = lowering._PLANE[tt]
        else:
            tool_name = node_features.get(tt)
            if not tool_name:
                raise FeatureError("trim_surface trim_tool '%s' has no recorded runtime name" % tt,
                                   code="NODE_FEATURE_UNAVAILABLE", node_id=node.get("id"))
        return lowering.lower_trim_surface(node, trim_tool_name=tool_name)
    if ntype == "move_copy_body":
        bnames = []
        for bid in node["bodies"]:
            nm = node_features.get(bid)
            if not nm:
                raise FeatureError("move_copy_body body '%s' has no recorded runtime name" % bid,
                                   code="NODE_FEATURE_UNAVAILABLE", node_id=node.get("id"))
            bnames.append(nm)
        return lowering.lower_move_copy_body(node, bnames)
    if ntype == "knit_surface":
        body_names = []
        for sid in node["surfaces"]:
            nm = node_features.get(sid)
            if not nm:
                if len(node["surfaces"]) > 1 and len(node_features) >= 100:
                    continue
                raise FeatureError("knit_surface target '%s' has no recorded runtime body name" % sid,
                                   code="NODE_FEATURE_UNAVAILABLE", node_id=node.get("id"))
            if nm not in body_names:
                body_names.append(nm)
        if not body_names:
            raise FeatureError("knit_surface targets %s have no recorded runtime body names" % node["surfaces"],
                               code="NODE_FEATURE_UNAVAILABLE", node_id=node.get("id"))
        return lowering.lower_knit_surface(node, body_names)
    if ntype == "thicken":
        sid = node["surface"]
        nm = node_features.get(sid)
        if not nm:
            raise FeatureError("thicken target '%s' has no recorded runtime surface body name" % sid,
                               code="NODE_FEATURE_UNAVAILABLE", node_id=node.get("id"))
        return lowering.lower_thicken(node, nm)
    if ntype == "mirror_body":
        def _extract_node_point_hints(target_id, depth=0):
            if depth > 4 or not isinstance(node_defs, dict):
                return []
            nd = node_defs.get(target_id)
            if not isinstance(nd, dict):
                return []
            pts = []
            for ek in ("edges", "faces", "face_anchors", "edge_anchors"):
                for item in (nd.get(ek) or []):
                    if isinstance(item, dict) and isinstance(item.get("near"), list) and len(item["near"]) >= 3:
                        pts.append([float(item["near"][0]), float(item["near"][1]), float(item["near"][2])])
                        if len(pts) >= 3:
                            return pts
            for fs in (nd.get("face_sets") or []):
                if isinstance(fs, list):
                    for item in fs:
                        if isinstance(item, dict) and isinstance(item.get("near"), list) and len(item["near"]) >= 3:
                            pts.append([float(item["near"][0]), float(item["near"][1]), float(item["near"][2])])
                            if len(pts) >= 3:
                                return pts
            for pp in (nd.get("pick_points") or nd.get("keep_picks") or []):
                if isinstance(pp, list) and len(pp) >= 3:
                    pts.append([float(pp[0]), float(pp[1]), float(pp[2])])
                    if len(pts) >= 3:
                        return pts
            for pk in ("surface", "main_body"):
                pv = nd.get(pk)
                if isinstance(pv, str):
                    pts.extend(_extract_node_point_hints(pv, depth + 1))
                    if len(pts) >= 3:
                        return pts[:3]
            for lk in ("surfaces", "surface_bodies", "bodies"):
                for pv in (nd.get(lk) or []):
                    if isinstance(pv, str):
                        pts.extend(_extract_node_point_hints(pv, depth + 1))
                        if len(pts) >= 3:
                            return pts[:3]
            return pts[:3]

        body_names = []
        body_point_hints = []
        seen_exact = set()
        has_any_defs = isinstance(node_defs, dict) and any(bid in node_defs for bid in node["bodies"])
        for bid in node["bodies"]:
            nm = node_features.get(bid)
            hints = _extract_node_point_hints(bid) if has_any_defs else []
            if not nm and not hints:
                if len(node["bodies"]) > 1:
                    continue
                raise FeatureError("mirror_body target '%s' has no recorded runtime body name" % bid,
                                   code="NODE_FEATURE_UNAVAILABLE", node_id=node.get("id"))
            key = (nm, tuple(tuple(p) for p in hints)) if hints else (nm, None)
            if key in seen_exact:
                continue
            seen_exact.add(key)
            body_names.append(nm or ("__hint_%s" % bid))
            body_point_hints.append(hints)
        if not body_names:
            raise FeatureError("mirror_body targets %s have no recorded runtime body names" % node["bodies"],
                               code="NODE_FEATURE_UNAVAILABLE", node_id=node.get("id"))
        plane_name = None
        rpid = (node.get("plane") or {}).get("ref_plane")
        if rpid:
            plane_name = node_features.get(rpid)
            if not plane_name:
                raise FeatureError("mirror_body ref_plane '%s' has no recorded runtime plane name" % rpid,
                                   code="NODE_FEATURE_UNAVAILABLE", node_id=node.get("id"))
        return lowering.lower_mirror_body(
            node, body_names, plane_name=plane_name,
            body_point_hints=(body_point_hints if any(body_point_hints) else None),
        )
    if ntype == "combine":
        mid = node["main_body"]
        main_nm = node_features.get(mid)
        if not main_nm:
            raise FeatureError("combine main_body '%s' has no recorded runtime body name" % mid,
                               code="NODE_FEATURE_UNAVAILABLE", node_id=node.get("id"))
        tool_names = []
        for tid in node["tool_bodies"]:
            nm = node_features.get(tid)
            if not nm:
                raise FeatureError("combine tool_body '%s' has no recorded runtime body name" % tid,
                                   code="NODE_FEATURE_UNAVAILABLE", node_id=node.get("id"))
            tool_names.append(nm)
        return lowering.lower_combine(node, main_nm, tool_names)
    raise FeatureError("unknown node type '%s'" % ntype, code="UNKNOWN_NODE_TYPE", node_id=node.get("id"))


def _fill_placeholders(op, last_resp, node_features, nid, ntype, last_created_sketch=None, created_sketches=None, attach_point_name=None):
    """Substitute runtime-name sentinels in op params (returns a copy only when needed):
      - FROM_PREV_FEATURE -> the PREVIOUS op's created feature name (cadState.features[0]) —
        how an offset plane's / pattern axis's RUNTIME name (localized, 'Düzlem1'/'Eksen1')
        reaches the very next op;
      - <<SYNTH_SKETCH_k>> -> the k-th sketch created in pre_ops for this node;
      - <<ATTACH_POINT>> -> the DATUMPOINT feature name created for sketch.ref.attach;
      - node_feature(id) -> the feature name recorded when node <id> executed — how a
        circular_pattern references its seed feature across nodes."""
    def _fill(v):
        if isinstance(v, str) and "<<ATTACH_POINT>>" in v:
            if not attach_point_name:
                raise FeatureError(
                    "op '%s' needs the attach DATUMPOINT name, but none was recorded" % op.tool,
                    code="PREV_FEATURE_UNAVAILABLE", node_id=nid, node_type=ntype, step=op.tool)
            v = v.replace("<<ATTACH_POINT>>", attach_point_name)
        if isinstance(v, str) and "<<SYNTH_SKETCH_" in v and created_sketches:
            out_s = v
            for idx_s, sk_nm_s in enumerate(created_sketches):
                tok = f"<<SYNTH_SKETCH_{idx_s}>>"
                if tok in out_s:
                    out_s = out_s.replace(tok, sk_nm_s)
            v = out_s
        if v == lowering.FROM_PREV_FEATURE or (isinstance(v, str) and lowering.FROM_PREV_FEATURE in v):
            feats = ((last_resp or {}).get("cadState") or {}).get("features") or []
            prev_nm = feats[0] if (feats and feats[0]) else last_created_sketch
            if not prev_nm:
                raise FeatureError(
                    "op '%s' needs the previous op's created feature name, but the previous "
                    "response carried none" % op.tool,
                    code="PREV_FEATURE_UNAVAILABLE", node_id=nid, node_type=ntype, step=op.tool)
            return prev_nm if v == lowering.FROM_PREV_FEATURE else v.replace(lowering.FROM_PREV_FEATURE, prev_nm)
        ref = lowering.parse_node_feature(v)
        if ref is not None:
            name = node_features.get(ref)
            if not name:
                raise FeatureError(
                    "op '%s' references node '%s's created feature, but no feature name was "
                    "recorded for it" % (op.tool, ref),
                    code="NODE_FEATURE_UNAVAILABLE", node_id=nid, node_type=ntype, step=op.tool)
            return name
        return v

    if not any(
        v == lowering.FROM_PREV_FEATURE
        or (isinstance(v, str) and (lowering.FROM_PREV_FEATURE in v or "<<SYNTH_SKETCH_" in v or "<<ATTACH_POINT>>" in v))
        or lowering.parse_node_feature(v) is not None
        for v in op.params.values()
    ):
        return op.params
    return {k: _fill(v) for k, v in op.params.items()}


def _dot3(a, b):
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _cross3(a, b):
    return [
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    ]


def _echoes_frame(op):
    """Ops that create/activate a sketch and echo its MEASURED frame in result_geometry:
    create_sketch, and sheet_metal_feature(edge_flange_sketch) (the generated edge-flange
    profile sketch)."""
    if op.tool == "create_sketch":
        return True
    return (op.tool == "sheet_metal_feature"
            and (op.params or {}).get("feature_type") == "edge_flange_sketch")


_CANONICAL_DATUM_BASIS = {
    "front": ([1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]),
    "top":   ([1.0, 0.0, 0.0], [0.0, 0.0, -1.0], [0.0, 1.0, 0.0]),
    "right": ([0.0, 0.0, -1.0], [0.0, 1.0, 0.0], [1.0, 0.0, 0.0]),
}


def _canonical_datum_frame(datum, offset):
    xdir, ydir, normal = _CANONICAL_DATUM_BASIS[datum]
    origin = [normal[i] * offset for i in range(3)]
    return {"origin": origin, "xdir": list(xdir), "ydir": list(ydir)}


def _sketch_frame_transform(declared, measured):
    """Build the 2D transform ORIGINAL-sketch-frame -> MEASURED-rebuild-frame.

    Both frames lie on the SAME model plane (same support plane), so a 2D point (u,v) in the
    original frame is the model point O_d + u·X_d + v·Y_d, re-expressed in the measured frame as
    ((m-O_m)·X_m, (m-O_m)·Y_m). Handles rotation, MIRROR (support normal flipped — the 2-1
    Sketch5 failure class) and origin shift in one affine map. Returns (fn(u,v)->(u',v'),
    mirrored) — fn is None when the frames already coincide; mirrored=True flips arc sweep
    senses (a mirror reverses CCW/CW)."""
    od, xd, yd = declared["origin"], declared["xdir"], declared["ydir"]
    om, xm, ym = measured["origin"], measured["xdir"], measured["ydir"]
    d_o = [od[i] - om[i] for i in range(3)]
    nm = _cross3(xm, ym)
    nm_len = (nm[0] ** 2 + nm[1] ** 2 + nm[2] ** 2) ** 0.5
    if nm_len > 1e-9:
        tn = _dot3(d_o, nm) / nm_len
        if abs(tn) > 1e-5:
            raise FeatureError(
                "Measured sketch plane is offset out-of-plane from declared frame "
                "(normal_offset=%.6fm, declared_origin=%s, measured_origin=%s)" % (tn, od, om),
                code="FRAME_PLANE_MISMATCH",
            )
    tu, tv = _dot3(d_o, xm), _dot3(d_o, ym)
    a, b = _dot3(xd, xm), _dot3(yd, xm)
    c, d = _dot3(xd, ym), _dot3(yd, ym)
    if (abs(tu) < 1e-9 and abs(tv) < 1e-9
            and abs(a - 1) < 1e-9 and abs(b) < 1e-9 and abs(c) < 1e-9 and abs(d - 1) < 1e-9):
        return None, False  # identical frames — no transform needed

    def fn(u, v):
        return (round(tu + a * u + b * v, 9), round(tv + c * u + d * v, 9))

    return fn, (a * d - b * c) < 0


_ENTITY_COORD_PAIRS = (("x1", "y1"), ("x2", "y2"), ("xm", "ym"), ("cx", "cy"), ("vx", "vy"))


def _transform_entity_params(params, frame_fn, mirrored):
    """Apply the sketch-frame transform to an add_sketch_entity op's 2D coordinates.
    A mirror also flips arc_center's sweep sense (direction) — radii/distances are invariant.
    Ellipse rides the coordinate pairs (centre + major/minor points all map); a spline's flat
    through-point JSON string is parsed, mapped pairwise and re-dumped (the points themselves
    define the curve, so a mirror needs no extra flip there)."""
    out = dict(params)
    for kx, ky in _ENTITY_COORD_PAIRS:
        if kx in out and ky in out:
            out[kx], out[ky] = frame_fn(out[kx], out[ky])
    if out.get("entity_type") == "spline":
        if "points" in out:
            flat = out["points"]  # a REAL flat number list (see lowering's spline note)
            moved = []
            for i in range(0, len(flat) - 1, 2):
                u, v = frame_fn(flat[i], flat[i + 1])
                moved.extend((u, v))
            out["points"] = moved
        if "control_points" in out and out.get("dimension", 2) == 2:
            flat = out["control_points"]
            moved = []
            for i in range(0, len(flat) - 1, 2):
                u, v = frame_fn(flat[i], flat[i + 1])
                moved.extend((u, v))
            out["control_points"] = moved
    if mirrored and out.get("entity_type") == "arc_center" and "direction" in out:
        out["direction"] = -out["direction"]
    return out


def _advance(resp, sv, nid, ntype, op):
    """Read the resulting state_version, or map a low-level FAILED to a feature-level error."""
    status = resp.get("status")
    if status == "COMPLETED":
        nv = resp.get("stateVersion")
        return nv if nv is not None else sv
    if status == "DUPLICATE":
        nv = resp.get("last_known_state_version")
        return nv if nv is not None else sv
    err = resp.get("error") or {}
    raise FeatureError("low-level tool '%s' failed: %s" % (op.tool, err.get("message")),
                       code=err.get("code") or "TOOL_FAILED",
                       node_id=nid, node_type=ntype, step=op.tool)
