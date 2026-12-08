"""Stage 4 Drawing Evidence wrapper (wraps existing Mechdog DXF reader without replacing it).

Adds source SHA-256 pinning, explicit field_status, canonical snapshot_sha256,
and independent PASS / FAIL / UNKNOWN drawing validation.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from typing import Any


def _canonical_sha256(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _file_sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _is_finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def wrap_drawing_evidence(
    source_path: str,
    raw_analysis: dict[str, Any],
    *,
    reader_version: str = "mechdog-dxf-reader/1",
) -> dict[str, Any]:
    """Pin an existing Mechdog DXF/DWG analysis payload with provenance & field_status."""
    abs_path = os.path.abspath(source_path)
    if not os.path.isfile(abs_path):
        raise FileNotFoundError(f"Drawing source file not found: {abs_path}")
    if not isinstance(raw_analysis, dict):
        raise ValueError("raw_analysis must be a dict")

    views = raw_analysis.get("views")
    dims = raw_analysis.get("dimensions")
    notes = raw_analysis.get("notes")
    title_block = raw_analysis.get("title_block")

    field_status = {
        "views": "EXTRACTED" if isinstance(views, list) and len(views) > 0 else ("NOT_PRESENT" if views == [] else "UNKNOWN"),
        "dimensions": "EXTRACTED" if isinstance(dims, list) and len(dims) > 0 else ("NOT_PRESENT" if dims == [] else "UNKNOWN"),
        "notes": "EXTRACTED" if isinstance(notes, list) and len(notes) > 0 else ("NOT_PRESENT" if notes == [] else "UNKNOWN"),
        "title_block": "EXTRACTED" if isinstance(title_block, dict) and bool(title_block) else "NOT_PRESENT",
    }

    return {
        "schema_version": "mechdog-drawing-evidence/1",
        "reader_version": reader_version,
        "source": {
            "path": abs_path,
            "filename": os.path.basename(abs_path),
            "bytes": os.path.getsize(abs_path),
            "sha256": _file_sha256(abs_path),
        },
        "units": raw_analysis.get("units"),
        "dimlfac": raw_analysis.get("dimlfac"),
        "field_status": field_status,
        "snapshot_sha256": _canonical_sha256(raw_analysis),
        "analysis": raw_analysis,
    }


def validate_drawing_evidence(
    evidence: dict[str, Any],
    expected_spec: dict[str, Any],
    *,
    tolerance: float = 1e-3,
) -> dict[str, Any]:
    """Independently validate pinned drawing evidence against expected_spec (PASS/FAIL/UNKNOWN)."""
    metrics: list[dict[str, Any]] = []

    def add(name: str, expected: Any, actual: Any, status: str, reason: str | None = None):
        metrics.append({
            "metric": name,
            "expected": expected,
            "actual": actual,
            "status": status,
            "reason": reason,
        })

    # Snapshot integrity check
    analysis = evidence.get("analysis")
    recorded_snap = evidence.get("snapshot_sha256")
    if isinstance(analysis, dict) and isinstance(recorded_snap, str):
        computed = _canonical_sha256(analysis)
        add(
            "drawing.snapshot_sha256", recorded_snap, computed,
            "PASS" if computed == recorded_snap else "FAIL",
            None if computed == recorded_snap else "drawing analysis payload tampered",
        )
    else:
        add("drawing.snapshot_sha256", recorded_snap, None, "UNKNOWN", "missing analysis or snapshot_sha256")

    if "source_sha256" in expected_spec:
        actual_sha = (evidence.get("source") or {}).get("sha256")
        exp_sha = expected_spec["source_sha256"]
        if actual_sha is None:
            add("drawing.source_sha256", exp_sha, None, "UNKNOWN", "missing source sha256")
        else:
            add("drawing.source_sha256", exp_sha, actual_sha, "PASS" if actual_sha == exp_sha else "FAIL")

    if "view_count" in expected_spec:
        views = (analysis or {}).get("views") if isinstance(analysis, dict) else None
        if not isinstance(views, list):
            add("drawing.view_count", expected_spec["view_count"], None, "UNKNOWN", "views missing")
        else:
            ok = len(views) == expected_spec["view_count"]
            add("drawing.view_count", expected_spec["view_count"], len(views), "PASS" if ok else "FAIL")

    if isinstance(expected_spec.get("required_dimensions"), list):
        dims = (analysis or {}).get("dimensions") if isinstance(analysis, dict) else None
        if not isinstance(dims, list):
            for idx, target in enumerate(expected_spec["required_dimensions"]):
                add(f"drawing.dim[{idx}]", target, None, "UNKNOWN", "dimensions missing")
        else:
            values = [d.get("value") for d in dims if isinstance(d, dict) and _is_finite(d.get("value"))]
            for idx, target in enumerate(expected_spec["required_dimensions"]):
                if not _is_finite(target):
                    add(f"drawing.dim[{idx}]", target, None, "UNKNOWN", "non-finite expected dimension")
                    continue
                matched = any(abs(v - float(target)) <= tolerance for v in values)
                add(
                    f"drawing.dim[{idx}]", float(target), values,
                    "PASS" if matched else "FAIL",
                    None if matched else f"expected dimension {target} not found within tolerance {tolerance}",
                )

    if isinstance(expected_spec.get("required_notes"), list):
        notes = (analysis or {}).get("notes") if isinstance(analysis, dict) else None
        if not isinstance(notes, list):
            for idx, note in enumerate(expected_spec["required_notes"]):
                add(f"drawing.note[{idx}]", note, None, "UNKNOWN", "notes missing")
        else:
            joined = "\n".join(str(n) for n in notes).lower()
            for idx, note in enumerate(expected_spec["required_notes"]):
                found = str(note).lower() in joined
                add(f"drawing.note[{idx}]", note, found, "PASS" if found else "FAIL")

    fail_cnt = sum(1 for m in metrics if m["status"] == "FAIL")
    unk_cnt = sum(1 for m in metrics if m["status"] == "UNKNOWN")
    verdict = "FAIL" if fail_cnt > 0 else ("UNKNOWN" if unk_cnt > 0 else "PASS")
    return {
        "schema_version": "mechdog-drawing-validation/1",
        "verdict": verdict,
        "fail_count": fail_cnt,
        "unknown_count": unk_cnt,
        "metrics": metrics,
    }
