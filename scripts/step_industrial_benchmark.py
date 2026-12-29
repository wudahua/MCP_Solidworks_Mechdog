#!/usr/bin/env python3
"""16-sample industrial STEP reverse-engineering benchmark (v0.33.0 baseline).

Covers:
- s01..s06: official step_reverse.corpus.BENCHMARK_PARTS (unchanged, len == 6)
- s07..s12: 6 additional industrial part archetypes (cbore, bolt-circle flange,
  countersink bracket, hexagonal blind pocket, thin-wall enclosure, 2-body pin+bush)
- real_01..real_04: optional read-only external industrial models via --external-dir
  (or MECHDOG_EXTERNAL_TEST_DIR env var)

Strictly read-only on all external source files; all temporary .SLDPRT/.STEP artifacts
are written into a scratch directory. By default preserves any pre-existing open
SolidWorks documents (--preserve-open-documents) and only closes documents created
by this benchmark run.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List

_REPO_ROOT = Path(__file__).resolve().parent.parent
_CLAUDE_DIR = _REPO_ROOT / "adapters" / "claude"
_PLANNER_DIR = _REPO_ROOT / "cad-planner"
_COMPILER_DIR = _REPO_ROOT / "compiler" / "solidworks"
for _p in (str(_CLAUDE_DIR), str(_PLANNER_DIR), str(_COMPILER_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import execution_client  # noqa: E402
import server  # noqa: E402
from step_reverse.corpus import BENCHMARK_PARTS  # noqa: E402
from step_reverse.pipeline import run_step_to_sldprt  # noqa: E402
from step_reverse.quiddity_adapter import (  # noqa: E402
    analyze_step_with_quiddity,
    extract_step_assembly_skeleton,
)


def _hex_profile(radius_m: float) -> List[Dict[str, Any]]:
    pts = [
        (radius_m * math.cos(i * math.pi / 3.0), radius_m * math.sin(i * math.pi / 3.0))
        for i in range(6)
    ]
    segs: List[Dict[str, Any]] = []
    for i in range(6):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % 6]
        segs.append({"kind": "line", "x1": round(x1, 9), "y1": round(y1, 9), "x2": round(x2, 9), "y2": round(y2, 9)})
    return segs


def _bolt_circle_nodes(count: int, pcd_r: float, hole_d: float, offset_z: float) -> List[Dict[str, Any]]:
    nodes: List[Dict[str, Any]] = []
    for i in range(count):
        ang = i * (2.0 * math.pi / count)
        cx = round(pcd_r * math.cos(ang), 9)
        cy = round(pcd_r * math.sin(ang), 9)
        sk_id = f"sk_bc{i+1}"
        cut_id = f"c_bc{i+1}"
        nodes.append({
            "id": sk_id, "type": "sketch",
            "ref": {"datum": "front", "offset": offset_z, "prefer_plane": True},
            "profile": [{"kind": "circle", "cx": cx, "cy": cy, "diameter": hole_d}],
        })
        nodes.append({
            "id": cut_id, "type": "extrude", "sketch": sk_id,
            "operation": "cut", "end": "through_all_both",
        })
    return nodes


EXTENDED_INDUSTRIAL_PARTS: List[Dict[str, Any]] = [
    {
        "id": "s07_counterbore_plate",
        "category": "counterbore_holes_array",
        "description": "90x70x16mm plate with 4x M8 counterbore holes (Ø14x8 + Ø9 through)",
        "ir": {
            "schema_version": "0.8.0-mechdog-draft",
            "kind": "part",
            "name": "s07_counterbore_plate",
            "units": "meters",
            "prefer_plane": True,
            "nodes": [
                {"id": "sk1", "type": "sketch", "ref": {"datum": "front", "offset": 0.008, "prefer_plane": True},
                 "profile": [{"kind": "rectangle", "cx": 0.0, "cy": 0.0, "width": 0.090, "height": 0.070}]},
                {"id": "b1", "type": "extrude", "sketch": "sk1", "operation": "boss", "end": "mid_plane", "depth": 0.016},
                {"id": "sk_t1", "type": "sketch", "ref": {"datum": "front", "offset": 0.016, "prefer_plane": True},
                 "profile": [
                     {"kind": "circle", "cx": -0.030, "cy": -0.020, "diameter": 0.009},
                     {"kind": "circle", "cx": 0.030, "cy": -0.020, "diameter": 0.009},
                     {"kind": "circle", "cx": 0.030, "cy": 0.020, "diameter": 0.009},
                     {"kind": "circle", "cx": -0.030, "cy": 0.020, "diameter": 0.009},
                 ]},
                {"id": "c_t1", "type": "extrude", "sketch": "sk_t1", "operation": "cut", "end": "through_all_both"},
                {"id": "sk_cb", "type": "sketch", "ref": {"datum": "front", "offset": 0.016, "prefer_plane": True},
                 "profile": [
                     {"kind": "circle", "cx": -0.030, "cy": -0.020, "diameter": 0.014},
                     {"kind": "circle", "cx": 0.030, "cy": -0.020, "diameter": 0.014},
                     {"kind": "circle", "cx": 0.030, "cy": 0.020, "diameter": 0.014},
                     {"kind": "circle", "cx": -0.030, "cy": 0.020, "diameter": 0.014},
                 ]},
                {"id": "c_cb", "type": "extrude", "sketch": "sk_cb", "operation": "cut", "end": "blind", "depth": 0.008, "reversed": True},
            ],
        },
    },
    {
        "id": "s08_bolt_circle_flange",
        "category": "circular_flange_bolt_circle",
        "description": "Ø100x12mm flange + Ø50x20mm hub + Ø24mm bore + 6x Ø8mm bolt circle (PCD 76mm)",
        "ir": {
            "schema_version": "0.8.0-mechdog-draft",
            "kind": "part",
            "name": "s08_bolt_circle_flange",
            "units": "meters",
            "prefer_plane": True,
            "nodes": [
                {"id": "sk1", "type": "sketch", "ref": {"datum": "front", "prefer_plane": True},
                 "profile": [{"kind": "circle", "cx": 0.0, "cy": 0.0, "diameter": 0.100}]},
                {"id": "b1", "type": "extrude", "sketch": "sk1", "operation": "boss", "end": "blind", "depth": 0.012},
                {"id": "sk2", "type": "sketch", "ref": {"datum": "front", "offset": 0.012, "prefer_plane": True},
                 "profile": [{"kind": "circle", "cx": 0.0, "cy": 0.0, "diameter": 0.050}]},
                {"id": "b2", "type": "extrude", "sketch": "sk2", "operation": "boss", "end": "blind", "depth": 0.020},
                {"id": "sk3", "type": "sketch", "ref": {"datum": "front", "offset": 0.032, "prefer_plane": True},
                 "profile": [{"kind": "circle", "cx": 0.0, "cy": 0.0, "diameter": 0.024}]},
                {"id": "c1", "type": "extrude", "sketch": "sk3", "operation": "cut", "end": "through_all_both"},
                *_bolt_circle_nodes(6, 0.038, 0.008, 0.012),
            ],
        },
    },
    {
        "id": "s09_countersink_bracket",
        "category": "countersink_holes_stepped",
        "description": "100x50x12mm plate with 2x Ø10mm holes + 2mm x 45deg top chamfers (countersink)",
        "ir": {
            "schema_version": "0.8.0-mechdog-draft",
            "kind": "part",
            "name": "s09_countersink_bracket",
            "units": "meters",
            "prefer_plane": True,
            "nodes": [
                {"id": "sk1", "type": "sketch", "ref": {"datum": "front", "prefer_plane": True},
                 "profile": [{"kind": "rectangle", "cx": 0.0, "cy": 0.0, "width": 0.100, "height": 0.050}]},
                {"id": "b1", "type": "extrude", "sketch": "sk1", "operation": "boss", "end": "blind", "depth": 0.012},
                {"id": "sk2", "type": "sketch", "ref": {"datum": "front", "offset": 0.012, "prefer_plane": True},
                 "profile": [{"kind": "circle", "cx": -0.028, "cy": 0.0, "diameter": 0.010}]},
                {"id": "c1", "type": "extrude", "sketch": "sk2", "operation": "cut", "end": "through_all_both"},
                {"id": "sk3", "type": "sketch", "ref": {"datum": "front", "offset": 0.012, "prefer_plane": True},
                 "profile": [{"kind": "circle", "cx": 0.028, "cy": 0.0, "diameter": 0.010}]},
                {"id": "c2", "type": "extrude", "sketch": "sk3", "operation": "cut", "end": "through_all_both"},
                {"id": "ch1", "type": "chamfer", "chamfer_type": "distance_angle", "distance": 0.002,
                 "angle": 0.7853981633974483,
                 "edges": [{"near": [-0.023, 0.0, 0.012]}, {"near": [0.033, 0.0, 0.012]}]},
            ],
        },
    },
    {
        "id": "s10_hex_pocket_block",
        "category": "polygon_blind_pocket",
        "description": "80x80x20mm block with centered regular hexagonal blind pocket (R=20mm, depth=8mm)",
        "ir": {
            "schema_version": "0.8.0-mechdog-draft",
            "kind": "part",
            "name": "s10_hex_pocket_block",
            "units": "meters",
            "prefer_plane": True,
            "nodes": [
                {"id": "sk1", "type": "sketch", "ref": {"datum": "front", "prefer_plane": True},
                 "profile": [{"kind": "rectangle", "cx": 0.0, "cy": 0.0, "width": 0.080, "height": 0.080}]},
                {"id": "b1", "type": "extrude", "sketch": "sk1", "operation": "boss", "end": "blind", "depth": 0.020},
                {"id": "sk2", "type": "sketch", "ref": {"datum": "front", "offset": 0.020, "prefer_plane": True},
                 "profile": _hex_profile(0.020)},
                {"id": "c1", "type": "extrude", "sketch": "sk2", "operation": "cut", "end": "blind", "depth": 0.008, "reversed": True},
            ],
        },
    },
    {
        "id": "s11_thin_wall_housing",
        "category": "thin_wall_enclosure",
        "description": "100x70x35mm hollowed 4mm-wall enclosure + 4x Ø6mm bottom mounting holes",
        "ir": {
            "schema_version": "0.8.0-mechdog-draft",
            "kind": "part",
            "name": "s11_thin_wall_housing",
            "units": "meters",
            "prefer_plane": True,
            "nodes": [
                {"id": "sk1", "type": "sketch", "ref": {"datum": "front", "prefer_plane": True},
                 "profile": [{"kind": "rectangle", "cx": 0.0, "cy": 0.0, "width": 0.100, "height": 0.070}]},
                {"id": "b1", "type": "extrude", "sketch": "sk1", "operation": "boss", "end": "blind", "depth": 0.035},
                {"id": "sk2", "type": "sketch", "ref": {"datum": "front", "offset": 0.035, "prefer_plane": True},
                 "profile": [{"kind": "rectangle", "cx": 0.0, "cy": 0.0, "width": 0.092, "height": 0.062}]},
                {"id": "c1", "type": "extrude", "sketch": "sk2", "operation": "cut", "end": "blind", "depth": 0.031, "reversed": True},
                {"id": "sk3", "type": "sketch", "ref": {"datum": "front", "offset": 0.004, "prefer_plane": True},
                 "profile": [
                     {"kind": "circle", "cx": -0.036, "cy": -0.022, "diameter": 0.006},
                     {"kind": "circle", "cx": 0.036, "cy": -0.022, "diameter": 0.006},
                     {"kind": "circle", "cx": 0.036, "cy": 0.022, "diameter": 0.006},
                     {"kind": "circle", "cx": -0.036, "cy": 0.022, "diameter": 0.006},
                 ]},
                {"id": "c2", "type": "extrude", "sketch": "sk3", "operation": "cut", "end": "through_all_both"},
            ],
        },
    },
    {
        "id": "s12_multi_body_pin_and_bush",
        "category": "multi_body_step",
        "description": "2 separated solid bodies: Ø20x50mm pin + Ø36/Ø22x30mm bushing sleeve",
        "ir": {
            "schema_version": "0.8.0-mechdog-draft",
            "kind": "part",
            "name": "s12_multi_body_pin_and_bush",
            "units": "meters",
            "prefer_plane": True,
            "nodes": [
                {"id": "sk1", "type": "sketch", "ref": {"datum": "front", "prefer_plane": True},
                 "profile": [{"kind": "circle", "cx": -0.030, "cy": 0.0, "diameter": 0.020}]},
                {"id": "b1", "type": "extrude", "sketch": "sk1", "operation": "boss", "end": "blind", "depth": 0.050},
                {"id": "sk2", "type": "sketch", "ref": {"datum": "front", "prefer_plane": True},
                 "profile": [
                     {"kind": "circle", "cx": 0.030, "cy": 0.0, "diameter": 0.036},
                     {"kind": "circle", "cx": 0.030, "cy": 0.0, "diameter": 0.022},
                 ]},
                {"id": "b2", "type": "extrude", "sketch": "sk2", "operation": "boss", "end": "blind", "depth": 0.030, "merge_result": False},
            ],
        },
    },
]

EXTERNAL_REAL_MODELS: List[Dict[str, str]] = [
    {
        "id": "real_01_assem001_skeleton",
        "kind": "step_assembly",
        "rel_path": "可折叠无动力万向脚轮小车底盘3D数模图纸 STEP格式/Assem001.STEP",
        "description": "Industrial folding caster cart chassis STEP assembly (zero-COM skeleton extraction)",
    },
    {
        "id": "real_02_h845_bottom_platform",
        "kind": "sldprt_readonly",
        "rel_path": "H-845_Bottom_Platform/H-845_Bottom_Platform.SLDPRT",
        "description": "Real H-845 hexapod bottom platform (.SLDPRT read-only -> STEP -> L5 reverse)",
    },
    {
        "id": "real_03_h845_actuator_bracket",
        "kind": "sldprt_readonly",
        "rel_path": "H-845_Actuator_Bracket/H-845_Actuator_Bracket.SLDPRT",
        "description": "Real H-845 actuator bracket (.SLDPRT read-only -> STEP -> L5 reverse)",
    },
    {
        "id": "real_04_small_semicircle",
        "kind": "sldprt_readonly",
        "rel_path": "Small Semicircle/Small Semicircle.SLDPRT",
        "description": "Real Small Semicircle part (.SLDPRT read-only -> STEP -> L5 reverse)",
    },
]

_PRESERVE_OPEN_DOCS: bool = True
_PREEXISTING_DOC_KEYS: set[str] = set()


def _detect_sw_version() -> str:
    try:
        health = execution_client.get_health()
        ver = health.get("swVersion")
        if ver:
            return str(ver)
    except Exception:
        pass
    return "unknown"


def _doc_keys(doc: Dict[str, Any]) -> set[str]:
    keys: set[str] = set()
    for field in ("title", "name", "path"):
        val = doc.get(field)
        if val:
            s = str(val).strip()
            if s:
                keys.add(s.lower())
                if field == "path":
                    keys.add(Path(s).name.lower())
    return keys


def _list_open_docs() -> List[Dict[str, Any]]:
    try:
        raw = server._call_raw("list_documents", {})
        feats = (raw.get("cadState") or {}).get("features") or []
        if feats:
            obj = json.loads(feats[0])
            return list(obj.get("documents") or [])
    except Exception:
        pass
    return []


def _snapshot_preexisting_docs() -> List[Dict[str, Any]]:
    docs = _list_open_docs()
    _PREEXISTING_DOC_KEYS.clear()
    for d in docs:
        _PREEXISTING_DOC_KEYS.update(_doc_keys(d))
    if docs:
        dirty_count = sum(1 for d in docs if d.get("dirty"))
        print(
            f"NOTE: Detected {len(docs)} pre-existing open SolidWorks document(s) "
            f"(dirty={dirty_count}); preserving them (--preserve-open-documents).",
            flush=True,
        )
    return docs


def _close_all_docs() -> None:
    if _PRESERVE_OPEN_DOCS:
        for d in _list_open_docs():
            if _doc_keys(d) & _PREEXISTING_DOC_KEYS:
                continue
            title = d.get("title") or d.get("name") or d.get("path")
            if title:
                try:
                    server._call_raw("close_document", {"document": str(title), "save": False})
                except Exception:
                    pass
        return
    try:
        resp = server._call_raw("close_document", {"close_all": True, "save": False})
        if isinstance(resp, dict) and resp.get("status") == "COMPLETED":
            return
    except Exception:
        pass
    for d in _list_open_docs():
        title = d.get("title") or d.get("name")
        if title:
            try:
                server._call_raw("close_document", {"document": title, "save": False})
            except Exception:
                pass


def _wait_step_file_ready(
    step_file: Path,
    timeout_s: float = 5.0,
    stable_interval_s: float = 0.1,
) -> bool:
    """Wait until exported STEP file exists, size stabilizes, and tail has END-ISO-10303-21;."""
    deadline = time.monotonic() + timeout_s
    prev_size = -1
    stable_hits = 0
    while True:
        if step_file.is_file():
            try:
                size = step_file.stat().st_size
            except OSError:
                size = 0
            if size > 0:
                if size == prev_size:
                    stable_hits += 1
                else:
                    prev_size = size
                    stable_hits = 1
                has_footer = False
                if stable_hits >= 2:
                    try:
                        with step_file.open("rb") as fh:
                            if size > 4096:
                                fh.seek(size - 4096)
                            tail = fh.read()
                        has_footer = b"END-ISO-10303-21;" in tail
                    except OSError:
                        has_footer = False
                    if has_footer:
                        return True
                    # Fallback if file lacks standard footer after stabilizing across multiple polls
                    if stable_hits >= 3:
                        return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(stable_interval_s)


def _summarize_step_report(sample_id: str, category: str, q_ms: float, q_res: Dict[str, Any], rep: Dict[str, Any]) -> Dict[str, Any]:
    nt = rep.get("native_tree") or {}
    geom = rep.get("geometry") or {}
    ed = rep.get("editability") or {}
    rl = rep.get("reload") or {}
    return {
        "id": sample_id,
        "category": category,
        "route": rep.get("engine"),
        "supported": rep.get("supported", True),
        "achieved_level": rep.get("achieved_level"),
        "quiddity_ms": round(q_ms, 1),
        "quiddity_face_count": q_res.get("face_count"),
        "quiddity_solid_count": q_res.get("solid_count") or q_res.get("body_count"),
        "quiddity_body_kinds": {
            "turned_bodies": len(q_res.get("turned_bodies") or []),
            "holes": len(q_res.get("holes") or []),
            "slots": len(q_res.get("slots") or []),
            "pockets": len(q_res.get("pockets") or []),
            "fillet_groups": len(q_res.get("fillet_groups") or []),
            "chamfers": len(q_res.get("chamfers") or []),
        },
        "native_features": nt.get("native_feature_count"),
        "imported_bodies": nt.get("imported_body_count"),
        "gate_e": ed.get("status"),
        "gate_f": rl.get("status"),
        "geometry_verdict": geom.get("verdict"),
        "dV": geom.get("dV"),
        "node_count": rep.get("node_count"),
        "elapsed_s": rep.get("elapsed_s"),
        "limitations": rep.get("limitations") or [],
    }


def _run_parametric_sample(spec: Dict[str, Any], work_dir: Path, sw_version: str) -> Dict[str, Any]:
    sid = spec["id"]
    ref_part = work_dir / f"{sid}_ref.SLDPRT"
    step_file = work_dir / f"{sid}.STEP"
    out_part = work_dir / f"{sid}_rebuilt.SLDPRT"

    _close_all_docs()
    build_out = server.submit_feature_graph(
        graph=json.dumps(spec["ir"]),
        fresh_document=True,
        close_previous=(not _PRESERVE_OPEN_DOCS),
        discard_on_failure=True,
    )
    if "COMPLETED" not in build_out:
        _close_all_docs()
        return {
            "id": sid,
            "category": spec["category"],
            "route": "ground_truth_build_failed",
            "supported": False,
            "achieved_level": "REF_BUILD_FAILED",
            "error": build_out[:300],
        }
    server.save_document(str(ref_part))
    exp_out = server.export_document("STEP", str(step_file))
    ready = _wait_step_file_ready(step_file)
    _close_all_docs()
    if not ready or not step_file.is_file() or step_file.stat().st_size == 0:
        return {
            "id": sid,
            "category": spec["category"],
            "route": "step_export_failed",
            "supported": False,
            "achieved_level": "STEP_EXPORT_FAILED",
            "error": exp_out[:300],
        }

    retried = False
    last_exc: Exception | None = None
    row: Dict[str, Any] | None = None
    for attempt in range(2):
        if attempt > 0:
            retried = True
            _close_all_docs()
            server.open_document(str(ref_part))
            exp_out = server.export_document("STEP", str(step_file))
            ready = _wait_step_file_ready(step_file)
            _close_all_docs()
            if not ready or not step_file.is_file() or step_file.stat().st_size == 0:
                return {
                    "id": sid,
                    "category": spec["category"],
                    "route": "step_export_failed",
                    "supported": False,
                    "achieved_level": "STEP_EXPORT_FAILED",
                    "retried": True,
                    "error": exp_out[:300],
                }
        try:
            tq0 = time.monotonic()
            q_res = analyze_step_with_quiddity(str(step_file))
            q_ms = (time.monotonic() - tq0) * 1000.0
            rep = run_step_to_sldprt(
                server,
                str(step_file),
                str(out_part),
                reference_sldprt=str(ref_part),
                sketch_mode="fully_defined",
                verify_gates=True,
                sw_version=sw_version,
            )
            _close_all_docs()
            row = _summarize_step_report(sid, spec["category"], q_ms, q_res, rep)
            if row.get("achieved_level") == "FAIL_GEOMETRY" and attempt == 0:
                continue
            break
        except Exception as ex:
            _close_all_docs()
            last_exc = ex
            if attempt == 0:
                continue
    if row is None:
        raise last_exc if last_exc is not None else RuntimeError(f"Failed sample {sid}")
    if retried:
        row["retried"] = True
    return row


def _run_external_sample(spec: Dict[str, str], work_dir: Path, sw_version: str, external_dir: str = "") -> Dict[str, Any]:
    sid = spec["id"]
    rel_path = spec["rel_path"]
    if not external_dir:
        return {
            "id": sid,
            "category": spec["kind"],
            "achieved_level": "MISSING_FILE",
            "path": rel_path,
            "note": "Pass --external-dir or set MECHDOG_EXTERNAL_TEST_DIR",
        }
    src_path = Path(external_dir) / rel_path
    if not src_path.is_file():
        cand_flat = Path(external_dir) / Path(rel_path).name
        if cand_flat.is_file():
            src_path = cand_flat
    if not src_path.is_file():
        return {"id": sid, "category": spec["kind"], "achieved_level": "MISSING_FILE", "path": str(src_path)}

    if spec["kind"] == "step_assembly":
        t0 = time.monotonic()
        skel = extract_step_assembly_skeleton(str(src_path))
        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
        u_parts = skel.get("part_count") if skel.get("part_count") is not None else skel.get("unique_part_count")
        l_inst = skel.get("instance_count") if skel.get("instance_count") is not None else skel.get("leaf_instance_count")
        return {
            "id": sid,
            "category": "real_step_assembly_skeleton",
            "route": "quiddity_zero_com_skeleton",
            "supported": bool(skel.get("available", skel.get("supported", True))),
            "achieved_level": "SKELETON_READY" if (u_parts or 0) > 0 else "FAILED",
            "quiddity_ms": elapsed_ms,
            "unique_parts": u_parts,
            "leaf_instances": l_inst,
            "elapsed_s": round(elapsed_ms / 1000.0, 3),
            "warnings": skel.get("warnings") or [],
        }

    # Read-only SLDPRT -> temporary STEP in scratch -> close source without saving -> reverse
    step_file = work_dir / f"{sid}.STEP"
    out_part = work_dir / f"{sid}_rebuilt.SLDPRT"
    _close_all_docs()
    open_out = server.open_document(str(src_path))
    if "FAILED" in open_out or "ERROR" in open_out:
        _close_all_docs()
        return {"id": sid, "category": "real_sldprt_to_step", "achieved_level": "OPEN_FAILED", "error": open_out[:240]}
    server.export_document("STEP", str(step_file))
    ready = _wait_step_file_ready(step_file)
    _close_all_docs()
    if not ready or not step_file.is_file() or step_file.stat().st_size == 0:
        return {"id": sid, "category": "real_sldprt_to_step", "achieved_level": "STEP_EXPORT_FAILED"}

    tq0 = time.monotonic()
    q_res = analyze_step_with_quiddity(str(step_file))
    q_ms = (time.monotonic() - tq0) * 1000.0
    rep = run_step_to_sldprt(
        server,
        str(step_file),
        str(out_part),
        reference_sldprt=str(src_path),
        sketch_mode="fully_defined",
        verify_gates=True,
        sw_version=sw_version,
    )
    _close_all_docs()
    return _summarize_step_report(sid, "real_sldprt_to_step", q_ms, q_res, rep)


def main() -> int:
    global _PRESERVE_OPEN_DOCS
    parser = argparse.ArgumentParser(description="Run 16-sample industrial STEP reverse benchmark on live SolidWorks.")
    parser.add_argument(
        "--out-json",
        default=str(Path(tempfile.gettempdir()) / "step-reverse-benchmark-latest.json"),
    )
    parser.add_argument("--only", default="", help="Comma-separated sample IDs to run.")
    parser.add_argument("--skip-external", action="store_true", help="Skip EXTERNAL_REAL_MODELS samples.")
    parser.add_argument(
        "--external-dir",
        default=os.getenv("MECHDOG_EXTERNAL_TEST_DIR", ""),
        help="Optional root directory overriding external real model paths (or set MECHDOG_EXTERNAL_TEST_DIR).",
    )
    parser.add_argument(
        "--preserve-open-documents",
        dest="preserve_open_documents",
        action="store_true",
        default=True,
        help="Preserve pre-existing open SolidWorks documents (default: enabled).",
    )
    parser.add_argument(
        "--close-all-documents",
        dest="preserve_open_documents",
        action="store_false",
        help="DESTRUCTIVE: close ALL open SolidWorks documents without saving (may discard unsaved work).",
    )
    args = parser.parse_args()
    _PRESERVE_OPEN_DOCS = bool(args.preserve_open_documents)

    selected = {x.strip() for x in args.only.split(",") if x.strip()} if args.only else None

    ready = server.ensure_ready()
    print("ensure_ready:", ready, flush=True)
    if "READY" not in ready or "com_attached=True" not in ready:
        print("ERROR: SolidWorks is not attached/ready.", file=sys.stderr)
        return 2

    if _PRESERVE_OPEN_DOCS:
        _snapshot_preexisting_docs()
    sw_version = _detect_sw_version()
    all_param = list(BENCHMARK_PARTS) + EXTENDED_INDUSTRIAL_PARTS
    results: List[Dict[str, Any]] = []
    t_all = time.monotonic()

    work_dir = Path(tempfile.mkdtemp(prefix="mechdog_step_bench_"))
    try:
        for spec in all_param:
            if selected and spec["id"] not in selected:
                continue
            print(f"=== {spec['id']} ({spec['category']}) ===", flush=True)
            try:
                row = _run_parametric_sample(spec, work_dir, sw_version)
            except Exception as ex:
                _close_all_docs()
                row = {
                    "id": spec["id"],
                    "category": spec["category"],
                    "route": "exception",
                    "supported": False,
                    "achieved_level": "EXCEPTION",
                    "error": f"{type(ex).__name__}: {ex}"[:500],
                }
            print(
                f"  -> level={row.get('achieved_level')} route={row.get('route')} "
                f"q={row.get('quiddity_ms')}ms verdict={row.get('geometry_verdict')} "
                f"dV={row.get('dV')} E={row.get('gate_e')} F={row.get('gate_f')} "
                f"t={row.get('elapsed_s')}s lims={row.get('limitations')}"
                + (f" err={row.get('error')}" if row.get("error") else ""),
                flush=True,
            )
            results.append(row)

        if not args.skip_external:
            for spec in EXTERNAL_REAL_MODELS:
                if selected and spec["id"] not in selected:
                    continue
                print(f"=== {spec['id']} ({spec['kind']}) ===", flush=True)
                try:
                    row = _run_external_sample(spec, work_dir, sw_version, external_dir=args.external_dir)
                except Exception as ex:
                    _close_all_docs()
                    row = {
                        "id": spec["id"],
                        "category": spec["kind"],
                        "route": "exception",
                        "supported": False,
                        "achieved_level": "EXCEPTION",
                        "error": f"{type(ex).__name__}: {ex}"[:500],
                    }
                print(f"  -> {json.dumps(row, ensure_ascii=False)}", flush=True)
                results.append(row)
    finally:
        # Always close SolidWorks documents BEFORE removing temp dir so Windows releases file locks.
        _close_all_docs()
        time.sleep(0.3)
        shutil.rmtree(work_dir, ignore_errors=True)

    out_path = Path(args.out_json)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "benchmark": "step_industrial_16_v0330",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "sw_version": sw_version,
        "mcp_version": (
            (_REPO_ROOT / "VERSION").read_text(encoding="utf-8").strip()
            if (_REPO_ROOT / "VERSION").is_file()
            else (server._repo_version() if hasattr(server, "_repo_version") else "unknown")
        ),
        "total_samples": len(results),
        "total_elapsed_s": round(time.monotonic() - t_all, 2),
        "summary": {
            "L5": sum(1 for r in results if r.get("achieved_level") == "L5"),
            "L4": sum(1 for r in results if r.get("achieved_level") == "L4"),
            "L3_OR_PARTIAL": sum(1 for r in results if r.get("achieved_level") == "L3_OR_PARTIAL"),
            "SKELETON_READY": sum(1 for r in results if r.get("achieved_level") == "SKELETON_READY"),
            "MISSING_FILE": sum(1 for r in results if r.get("achieved_level") == "MISSING_FILE"),
            "FAIL_OR_UNSUPPORTED": sum(
                1 for r in results
                if r.get("achieved_level") not in ("L5", "L4", "L3_OR_PARTIAL", "SKELETON_READY", "MISSING_FILE")
            ),
        },
        "results": results,
    }
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"DONE -> {out_path} | summary={payload['summary']} | elapsed={payload['total_elapsed_s']}s", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
