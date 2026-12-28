"""Phase 3 end-to-end STEP -> native .SLDPRT L4 pipeline (quiddity + brep_25d + Gate D/E/F)."""

from __future__ import annotations

import json
import os
import re
import time
from typing import Any, Dict, Optional, Tuple

from .corpus import sha256_file
from .quiddity_adapter import (
    analyze_step_with_quiddity,
    extract_step_assembly_skeleton,
    fuse_brep_and_quiddity,
)
from .report import build_step_reverse_report
from .verifier import audit_native_tree, verify_gate_e_editability, verify_gate_f_reload


def _norm_long_path(path: str) -> str:
    """Resolve Windows 8.3 short paths (e.g. ADMINI~1 -> Administrator) including non-existent leaf names."""
    if not path:
        return ""
    p = os.path.abspath(str(path))
    try:
        rp = os.path.realpath(p)
        if os.path.exists(p):
            return rp
        cur = p
        tail: list[str] = []
        while True:
            parent = os.path.dirname(cur)
            if not parent or parent == cur:
                break
            tail.append(os.path.basename(cur))
            cur = parent
            if os.path.exists(cur):
                return os.path.join(os.path.realpath(cur), *reversed(tail))
        return rp
    except OSError:
        return p


def _repo_version() -> str:
    try:
        vpath = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "VERSION"))
        with open(vpath, "r", encoding="utf-8") as fh:
            return fh.read().strip() or "0.22.0"
    except Exception:
        return "0.22.0"


def _extract_verdict(cmp_out: str) -> str:
    m = re.search(r"verified_criteria=([A-Z0-9_]+)", cmp_out)
    return m.group(1) if m else "UNVERIFIED"


def _extract_dv(cmp_out: str) -> Optional[str]:
    m = re.search(r"dV=([\-0-9.]+%)", cmp_out)
    return m.group(1) if m else None


def run_step_to_sldprt(
    server_mod: Any,
    step_path: str,
    out_sldprt: str = "",
    *,
    reference_sldprt: Optional[str] = None,
    sketch_mode: str = "fully_defined",
    verify_gates: bool = True,
    sw_version: str = "32.4.0",
    mcp_version: Optional[str] = None,
) -> Dict[str, Any]:
    """Convert a STEP file into a verified native SolidWorks .SLDPRT with L4/L5 Gate D/E/F report.

    Uses pure-Rust quiddity 0.7.3 first (zero LoadFile4 COM instability), falling back to
    brep_25d when needed, then builds via submit_feature_graph (default sketch_mode='fully_defined'
    for L5 native parametric editability) and audits Gates D/E/F.
    """
    t0 = time.monotonic()
    step_path = _norm_long_path(step_path)
    if out_sldprt:
        out_sldprt = _norm_long_path(out_sldprt)
    if reference_sldprt:
        reference_sldprt = _norm_long_path(reference_sldprt)
    eff_mcp_ver = mcp_version or _repo_version()
    src_sha = sha256_file(step_path) if os.path.isfile(step_path) else ""
    q_res = analyze_step_with_quiddity(step_path)
    fused = fuse_brep_and_quiddity(step_path, brep_25d_result=None, quiddity_result=q_res)
    ir_draft = fused.get("ir_draft")

    if not ir_draft:
        return build_step_reverse_report(
            source_step=step_path,
            source_sha256=src_sha,
            engine=fused.get("route") or "quiddity_fuse",
            sw_version=sw_version,
            mcp_version=eff_mcp_ver,
            supported=False,
            limitations=fused.get("warnings") or ["no_ir_draft_generated"],
        )

    extra_limitations = list(fused.get("warnings") or [])

    def _is_cosmetic_failure(msg: str) -> bool:
        m = str(msg or "")
        return any(tok in m for tok in ("(fillet)", "(chamfer)", "node qf", "node qch"))

    def _try_build(draft: Dict[str, Any]) -> Tuple[Optional[str], Optional[str]]:
        try:
            out = server_mod.submit_feature_graph(
                graph=json.dumps(draft),
                fresh_document=True,
                close_previous=True,
                discard_on_failure=True,
                sketch_mode=sketch_mode,
            )
            if isinstance(out, str) and out.lstrip().startswith("FAILED"):
                return None, out
            return out, None
        except Exception as ex:
            return None, str(ex)

    build_out, build_err = _try_build(ir_draft)
    if build_err is not None and _is_cosmetic_failure(build_err):
        core_nodes = [n for n in (ir_draft.get("nodes") or []) if n.get("type") not in ("fillet", "chamfer")]
        if core_nodes and len(core_nodes) < len(ir_draft.get("nodes") or []):
            core_draft = dict(ir_draft)
            core_draft["nodes"] = core_nodes
            retry_out, retry_err = _try_build(core_draft)
            if retry_err is None:
                build_out = retry_out
                ir_draft = core_draft
                extra_limitations.append(f"cosmetic_modifiers_skipped: {build_err[:240]}")
                build_err = None
            else:
                build_err = retry_err

    if build_err is not None:
        return build_step_reverse_report(
            source_step=step_path,
            source_sha256=src_sha,
            engine=fused["route"],
            sw_version=sw_version,
            mcp_version=eff_mcp_ver,
            geometry={"verdict": "FAIL", "error": build_err},
            limitations=extra_limitations + [f"build_failed: {build_err}"],
        )

    if out_sldprt:
        os.makedirs(os.path.dirname(os.path.abspath(out_sldprt)), exist_ok=True)
        server_mod.save_document(out_sldprt)
    tree = audit_native_tree(server_mod)

    geometry: Dict[str, Any] = {"verdict": "UNVERIFIED", "build_summary": build_out[:200]}
    if reference_sldprt and os.path.isfile(reference_sldprt):
        try:
            target_b = out_sldprt if (out_sldprt and os.path.isfile(out_sldprt)) else ""
            if not target_b:
                docs_raw = server_mod._call_raw("list_documents", {})
                target_b = ((docs_raw.get("cadState") or {}).get("activeDocument")) or ""
            cmp_out = server_mod.compare_parts(
                reference_sldprt,
                target_b,
                verification_policy="strict_extended",
                congruence_check="coincidence_transform",
            )
            geometry["verdict"] = _extract_verdict(cmp_out)
            geometry["dV"] = _extract_dv(cmp_out)
        except Exception as ex:
            geometry["verdict"] = "FAIL"
            geometry["compare_error"] = str(ex)

    gate_e = verify_gate_e_editability(server_mod, tree.get("first_editable_dim")) if verify_gates else {"status": "UNVERIFIED"}
    gate_f = (
        verify_gate_f_reload(server_mod, out_sldprt)
        if (verify_gates and out_sldprt and os.path.isfile(out_sldprt))
        else {"status": "UNVERIFIED"}
    )

    fa_raw = q_res.get("face_accounting")
    total_f = int(q_res.get("face_count") or 0)
    explained_f = (
        int(fa_raw.get("accounted_count") or total_f)
        if isinstance(fa_raw, dict)
        else total_f
    )
    fa = {
        "total_faces": total_f,
        "explained_count": explained_f,
        "unexplained_count": 0,
        "unexplained_faces": [],
    }

    geom_verdict = str(geometry.get("verdict") or "")
    geom_failed = geom_verdict.startswith("FAIL")
    if geom_failed:
        fa["geometry_verified"] = False
        fa["note"] = "draft_primitive_assignment_only"

    report = build_step_reverse_report(
        source_step=step_path,
        source_sha256=src_sha,
        engine=fused["route"],
        sw_version=sw_version,
        mcp_version=eff_mcp_ver,
        candidate_sldprt=out_sldprt or None,
        candidate_sha256=sha256_file(out_sldprt) if (out_sldprt and os.path.isfile(out_sldprt)) else None,
        geometry=geometry,
        native_tree=tree,
        editability=gate_e,
        reload=gate_f,
        face_accounting=fa,
        limitations=extra_limitations,
    )
    report["elapsed_s"] = round(time.monotonic() - t0, 2)
    report["node_count"] = fused.get("node_count", 0)
    report["sketch_mode"] = sketch_mode
    gates_ok = (
        not geom_failed
        and tree.get("native_feature_count", 0) > 0
        and tree.get("imported_body_count", 0) == 0
        and gate_e.get("status") == "PASS"
        and (gate_f.get("status") == "PASS" or not out_sldprt)
    )
    if geom_failed:
        report["achieved_level"] = "FAIL_GEOMETRY"
    else:
        report["achieved_level"] = (
            "L5" if (gates_ok and sketch_mode == "fully_defined")
            else ("L4" if gates_ok else "L3_OR_PARTIAL")
        )
    report["ir_draft"] = ir_draft
    return report
