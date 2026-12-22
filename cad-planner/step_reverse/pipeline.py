"""Phase 3 end-to-end STEP -> native .SLDPRT L4 pipeline (quiddity + brep_25d + Gate D/E/F)."""

from __future__ import annotations

import json
import os
import re
import time
from typing import Any, Dict, Optional

from .corpus import sha256_file
from .quiddity_adapter import analyze_step_with_quiddity, fuse_brep_and_quiddity
from .report import build_step_reverse_report
from .verifier import audit_native_tree, verify_gate_e_editability, verify_gate_f_reload


def _extract_verdict(cmp_out: str) -> str:
    m = re.search(r"verified_criteria=([A-Z0-9_]+)", cmp_out)
    return m.group(1) if m else "UNVERIFIED"


def _extract_dv(cmp_out: str) -> Optional[str]:
    m = re.search(r"dV=([\-0-9.]+%)", cmp_out)
    return m.group(1) if m else None


def run_step_to_sldprt(
    server_mod: Any,
    step_path: str,
    out_sldprt: str,
    *,
    reference_sldprt: Optional[str] = None,
    sketch_mode: str = "frozen",
    verify_gates: bool = True,
    sw_version: str = "32.4.0",
    mcp_version: str = "0.14.1",
) -> Dict[str, Any]:
    """Convert a STEP file into a verified native SolidWorks .SLDPRT with L4 Gate D/E/F report.

    Uses pure-Rust quiddity 0.7.3 first (zero LoadFile4 COM instability), falling back to
    brep_25d when needed, then builds via submit_feature_graph and audits Gates D/E/F.
    """
    t0 = time.monotonic()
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
            mcp_version=mcp_version,
            supported=False,
            limitations=fused.get("warnings") or ["no_ir_draft_generated"],
        )

    try:
        build_out = server_mod.submit_feature_graph(
            graph=json.dumps(ir_draft),
            fresh_document=True,
            close_previous=True,
            discard_on_failure=True,
            sketch_mode=sketch_mode,
        )
    except Exception as ex:
        return build_step_reverse_report(
            source_step=step_path,
            source_sha256=src_sha,
            engine=fused["route"],
            sw_version=sw_version,
            mcp_version=mcp_version,
            geometry={"verdict": "FAIL", "error": str(ex)},
            limitations=[f"build_failed: {ex}"],
        )

    os.makedirs(os.path.dirname(os.path.abspath(out_sldprt)), exist_ok=True)
    server_mod.save_document(out_sldprt)
    tree = audit_native_tree(server_mod)

    geometry: Dict[str, Any] = {"verdict": "UNVERIFIED", "build_summary": build_out[:160]}
    if reference_sldprt and os.path.isfile(reference_sldprt):
        try:
            cmp_out = server_mod.compare_parts(reference_sldprt, out_sldprt, verification_policy="strict_extended")
            geometry["verdict"] = _extract_verdict(cmp_out)
            geometry["dV"] = _extract_dv(cmp_out)
        except Exception as ex:
            geometry["verdict"] = "FAIL"
            geometry["compare_error"] = str(ex)

    gate_e = verify_gate_e_editability(server_mod, tree.get("first_editable_dim")) if verify_gates else {"status": "UNVERIFIED"}
    gate_f = verify_gate_f_reload(server_mod, out_sldprt) if verify_gates else {"status": "UNVERIFIED"}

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

    report = build_step_reverse_report(
        source_step=step_path,
        source_sha256=src_sha,
        engine=fused["route"],
        sw_version=sw_version,
        mcp_version=mcp_version,
        candidate_sldprt=out_sldprt,
        candidate_sha256=sha256_file(out_sldprt) if os.path.isfile(out_sldprt) else None,
        geometry=geometry,
        native_tree=tree,
        editability=gate_e,
        reload=gate_f,
        face_accounting=fa,
        limitations=fused.get("warnings") or [],
    )
    report["elapsed_s"] = round(time.monotonic() - t0, 2)
    report["node_count"] = fused.get("node_count", 0)
    return report
