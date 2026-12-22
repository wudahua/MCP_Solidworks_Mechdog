"""Unified Observation/Hypothesis/Operation evidence model & step-reverse-report/1 builder."""

from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import Any, Dict, List, Optional


VALID_STATUSES = (
    "PASS",
    "PASS_GEOMETRY_EQUIVALENT",
    "PARTIAL",
    "FAIL",
    "UNVERIFIED",
    "UNSUPPORTED",
    "AMBIGUOUS",
)


@dataclass
class Observation:
    id: str
    kind: str
    measurements: Dict[str, Any]
    source_engine: str  # measured_step | quiddity | featureworks | solidworks_readback | brep_25d
    face_indices: List[int] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class Hypothesis:
    id: str
    kind: str
    parameters: Dict[str, Any]
    evidence: List[str]
    status: str = "candidate"  # candidate | verified | rejected | ambiguous

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class Operation:
    id: str
    op_type: str
    parameters: Dict[str, Any]
    depends_on: List[str] = field(default_factory=list)
    hypothesis: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def classify_reverse_status(
    *,
    supported: bool = True,
    ambiguous: bool = False,
    geometry_verdict: str = "UNVERIFIED",
    native_feature_count: int = 0,
    imported_body_count: int = 0,
    error_feature_count: int = 0,
    unexplained_face_count: int = 0,
    editability_status: str = "UNVERIFIED",
    reload_status: str = "UNVERIFIED",
) -> str:
    """Fail-closed status classifier matching STEP research plan §14.3."""
    if not supported:
        return "UNSUPPORTED"
    if ambiguous:
        return "AMBIGUOUS"
    if error_feature_count > 0 or geometry_verdict == "FAIL" or editability_status == "FAIL" or reload_status == "FAIL":
        return "FAIL"
    if native_feature_count <= 0:
        return "FAIL" if geometry_verdict != "UNVERIFIED" else "UNVERIFIED"
    if imported_body_count > 0 or unexplained_face_count > 0:
        return "PARTIAL"
    if geometry_verdict == "UNVERIFIED" or editability_status == "UNVERIFIED" or reload_status == "UNVERIFIED":
        return "UNVERIFIED"
    if geometry_verdict == "PASS_GEOMETRY_EQUIVALENT":
        return "PASS_GEOMETRY_EQUIVALENT"
    if geometry_verdict in ("PASS", "PASS_STRICT", "PASS_STRICT_EXTENDED"):
        return "PASS"
    return "UNVERIFIED"


def build_step_reverse_report(
    *,
    source_step: str,
    source_sha256: str,
    engine: str,
    sw_version: str,
    mcp_version: str,
    candidate_sldprt: Optional[str] = None,
    candidate_sha256: Optional[str] = None,
    geometry: Optional[Dict[str, Any]] = None,
    native_tree: Optional[Dict[str, Any]] = None,
    editability: Optional[Dict[str, Any]] = None,
    reload: Optional[Dict[str, Any]] = None,
    face_accounting: Optional[Dict[str, Any]] = None,
    limitations: Optional[List[str]] = None,
    supported: bool = True,
    ambiguous: bool = False,
) -> Dict[str, Any]:
    geo = geometry or {"verdict": "UNVERIFIED"}
    tree = native_tree or {"native_feature_count": 0, "imported_body_count": 0, "error_feature_count": 0}
    edit = editability or {"status": "UNVERIFIED", "tested_dimensions": 0, "passed": 0}
    rel = reload or {"status": "UNVERIFIED"}
    fa = face_accounting or {"total_faces": 0, "explained_count": 0, "unexplained_count": 0, "unexplained_faces": []}

    status = classify_reverse_status(
        supported=supported,
        ambiguous=ambiguous,
        geometry_verdict=str(geo.get("verdict") or "UNVERIFIED"),
        native_feature_count=int(tree.get("native_feature_count") or 0),
        imported_body_count=int(tree.get("imported_body_count") or 0),
        error_feature_count=int(tree.get("error_feature_count") or 0),
        unexplained_face_count=int(fa.get("unexplained_count") or 0),
        editability_status=str(edit.get("status") or "UNVERIFIED"),
        reload_status=str(rel.get("status") or "UNVERIFIED"),
    )
    return {
        "schema": "mechdog.step-reverse-report/1",
        "engine": engine,
        "sw_version": sw_version,
        "mcp_version": mcp_version,
        "source_step": source_step,
        "source_sha256": source_sha256,
        "candidate_sldprt": candidate_sldprt,
        "candidate_sha256": candidate_sha256,
        "status": status,
        "geometry": geo,
        "native_tree": tree,
        "editability": edit,
        "reload": rel,
        "face_accounting": fa,
        "limitations": list(limitations or []),
    }
