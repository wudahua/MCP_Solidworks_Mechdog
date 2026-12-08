"""Offline unit tests for Stage S4 curved durable references (r9-evidence/1 & r9-request/1)."""
from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import sys
import unittest

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_ADAPTER_DIR = os.path.dirname(_TESTS_DIR)
_REPO_ROOT = os.path.normpath(os.path.join(_ADAPTER_DIR, "..", ".."))
_COMPILER_ROOT = os.path.join(_REPO_ROOT, "compiler", "solidworks")

for _p in (_ADAPTER_DIR, _COMPILER_ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from pycompiler import durable_reference as dr  # noqa: E402
import server  # noqa: E402


def _make_r9_evidence(faces: list[dict], edges: list[dict], *, state_version: int = 5) -> dict:
    topology = {"faces": faces, "edges": edges}
    payload = json.dumps(topology, separators=(",", ":"))
    snap_sha = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    src_sha = hashlib.sha256(b"dummy-part-bytes").hexdigest()
    return {
        "schema_version": "r9-evidence/1",
        "binding": {
            "server_instance": "srv-r9",
            "state_version": state_version,
            "document_id": "doc-1",
            "path": "C:/tmp/part_r9.SLDPRT",
            "title": "part_r9.SLDPRT",
            "configuration": "Default",
            "solidworks_version": "32.4.0",
            "update_stamp": 12,
            "units": "m",
            "coordinate_system": "model",
            "snapshot_sha256": snap_sha,
            "source_sha256": src_sha,
            "evidence_schema": "r9-evidence/1",
        },
        "complete": True,
        "face_count": len(faces),
        "edge_count": len(edges),
        "faces": faces,
        "edges": edges,
        "snapshot_payload": payload,
        "raw_faces": [{"i": f["i"]} for f in faces],
        "raw_edges": [{"i": e["i"]} for e in edges],
        "field_status": "extracted",
        "provenance_scope": "current_face_owner; edge_adjacent_owner_pair",
    }


def _sample_cylinder_and_circle_evidence() -> dict:
    owner_boss = {"name": "Boss-Extrude1", "type": "Extrusion"}
    faces = [
        {
            "i": 0, "errors": [], "kind": "plane", "owner": owner_boss,
            "area": math.pi * 0.01**2, "loop_count": 1,
            "normal": [0.0, 0.0, 1.0], "point": [0.0, 0.0, 0.05],
            "adjacent_indices": [1], "adjacent_kinds": ["cylinder"], "adjacent_owners": [owner_boss],
        },
        {
            "i": 1, "errors": [], "kind": "cylinder", "owner": owner_boss,
            "area": 2.0 * math.pi * 0.01 * 0.05, "loop_count": 2,
            "axis_origin": [0.0, 0.0, 0.0], "axis_direction": [0.0, 0.0, 1.0],
            "radius": 0.01, "point": [0.01, 0.0, 0.025],
            "adjacent_indices": [0, 2], "adjacent_kinds": ["plane", "plane"], "adjacent_owners": [owner_boss, owner_boss],
        },
        {
            "i": 2, "errors": [], "kind": "plane", "owner": owner_boss,
            "area": math.pi * 0.01**2, "loop_count": 1,
            "normal": [0.0, 0.0, -1.0], "point": [0.0, 0.0, 0.0],
            "adjacent_indices": [1], "adjacent_kinds": ["cylinder"], "adjacent_owners": [owner_boss],
        },
    ]
    edge_owner = {"name": "Boss-Extrude1|Boss-Extrude1", "type": "Extrusion|Extrusion"}
    edges = [
        {
            "i": 0, "errors": [], "kind": "circle", "owner": edge_owner,
            "center": [0.0, 0.0, 0.05], "axis": [0.0, 0.0, 1.0], "radius": 0.01,
            "point": [0.0, 0.0, 0.05], "length": 2.0 * math.pi * 0.01,
            "adjacent_indices": [0, 1], "adjacent_kinds": ["plane", "cylinder"], "adjacent_owners": [owner_boss, owner_boss],
        },
        {
            "i": 1, "errors": [], "kind": "circle", "owner": edge_owner,
            "center": [0.0, 0.0, 0.0], "axis": [0.0, 0.0, 1.0], "radius": 0.01,
            "point": [0.0, 0.0, 0.0], "length": 2.0 * math.pi * 0.01,
            "adjacent_indices": [2, 1], "adjacent_kinds": ["plane", "cylinder"], "adjacent_owners": [owner_boss, owner_boss],
        },
    ]
    return _make_r9_evidence(faces, edges)


def _sample_bspline_evidence() -> dict:
    owner_loft = {"name": "Loft1", "type": "Blend"}
    samples = [
        {"point": [0.01, 0.00, 0.01], "normal": [1.0, 0.0, 0.0]},
        {"point": [0.012, 0.00, 0.03], "normal": [0.9961947, 0.0, -0.0871557]},
        {"point": [0.015, 0.00, 0.05], "normal": [0.9961947, 0.0, -0.0871557]},
    ]
    faces = [
        {
            "i": 0, "errors": [], "kind": "bspline", "owner": owner_loft,
            "area": 0.0025, "loop_count": 1,
            "uv_samples": samples,
            "sample_bbox": [0.01, 0.0, 0.01, 0.015, 0.0, 0.05],
            "point": [0.012333, 0.0, 0.03],
            "adjacent_indices": [1], "adjacent_kinds": ["plane"], "adjacent_owners": [owner_loft],
        },
        {
            "i": 1, "errors": [], "kind": "plane", "owner": owner_loft,
            "area": 0.001, "loop_count": 1,
            "normal": [0.0, 0.0, 1.0], "point": [0.0, 0.0, 0.05],
            "adjacent_indices": [0], "adjacent_kinds": ["bspline"], "adjacent_owners": [owner_loft],
        },
    ]
    return _make_r9_evidence(faces, [])


class StageS4CurvedReferenceTests(unittest.TestCase):
    def test_cylinder_face_resolves_across_axis_origin_slide_and_index_shift(self):
        src = _sample_cylinder_and_circle_evidence()
        req = dr.build_reference_request(src, "face", 1, role="cylindrical_wall")
        self.assertEqual(req["schema_version"], "r9-request/1")

        # Shift axis_origin along Z axis and reverse axis_direction sign -> still same cylinder!
        cur_faces = copy.deepcopy(src["faces"])
        cur_faces[1]["axis_origin"] = [0.0, 0.0, 0.04]
        cur_faces[1]["axis_direction"] = [0.0, 0.0, -1.0]
        cur = _make_r9_evidence(cur_faces, copy.deepcopy(src["edges"]), state_version=6)

        res = dr.resolve_reference(req, cur)
        self.assertEqual(res["status"], "RESOLVED", res)
        self.assertEqual(res["policy_version"], dr.POLICY_VERSION_R9)
        self.assertEqual(res["selected"], {"entity_kind": "face", "index": 1})

    def test_circle_edge_resolves_seam_invariantly_and_rejects_wrong_radius(self):
        src = _sample_cylinder_and_circle_evidence()
        req = dr.build_reference_request(src, "edge", 0, role="top_chamfer_circle")
        res = dr.resolve_reference(req, src)
        self.assertEqual(res["status"], "RESOLVED", res)
        self.assertEqual(res["selected"], {"entity_kind": "edge", "index": 0})

        # Change radius beyond 2% -> UNRESOLVED
        drifted_edges = copy.deepcopy(src["edges"])
        drifted_edges[0]["radius"] = 0.012
        cur_bad = _make_r9_evidence(copy.deepcopy(src["faces"]), drifted_edges, state_version=7)
        res_bad = dr.resolve_reference(req, cur_bad)
        self.assertEqual(res_bad["status"], "UNRESOLVED")

    def test_bspline_face_resolves_under_uv_permutation_and_rejects_normal_flip(self):
        src = _sample_bspline_evidence()
        req = dr.build_reference_request(src, "face", 0, role="hull_loft_face", surface_point_tol_m=0.001, normal_angle_tol_deg=5.0)
        # Reorder UV samples + perturb point by 0.2mm (within 1mm tol)
        cur_faces = copy.deepcopy(src["faces"])
        cur_faces[0]["uv_samples"] = list(reversed(cur_faces[0]["uv_samples"]))
        cur_faces[0]["uv_samples"][0]["point"][0] += 0.0002
        cur = _make_r9_evidence(cur_faces, [], state_version=8)
        res = dr.resolve_reference(req, cur)
        self.assertEqual(res["status"], "RESOLVED", res)
        self.assertEqual(res["selected"], {"entity_kind": "face", "index": 0})

        # Flip normal -> UNRESOLVED
        flipped_faces = copy.deepcopy(src["faces"])
        for s in flipped_faces[0]["uv_samples"]:
            s["normal"] = [-c for c in s["normal"]]
        cur_flip = _make_r9_evidence(flipped_faces, [], state_version=9)
        res_flip = dr.resolve_reference(req, cur_flip)
        self.assertEqual(res_flip["status"], "UNRESOLVED")

    def test_ambiguous_curved_faces_fail_closed(self):
        src = _sample_bspline_evidence()
        req = dr.build_reference_request(src, "face", 0, role="hull_loft_face")
        # Duplicate identical bspline face at index 2 -> AMBIGUOUS (must never tie-break!)
        dup_faces = copy.deepcopy(src["faces"])
        dup = copy.deepcopy(dup_faces[0])
        dup["i"] = 2
        dup_faces.append(dup)
        cur_amb = _make_r9_evidence(dup_faces, [], state_version=10)
        res = dr.resolve_reference(req, cur_amb)
        self.assertEqual(res["status"], "AMBIGUOUS")
        self.assertIsNone(res["selected"])

    def test_adapter_build_and_resolve_r9_roundtrip(self):
        src = _sample_cylinder_and_circle_evidence()
        req_str = server.build_reference_request(json.dumps(src), "edge", 0, role="top_fillet")
        req_obj = json.loads(req_str)
        self.assertEqual(req_obj["schema_version"], "r9-request/1")

        out_str = server.resolve_durable_reference(req_str, json.dumps(src))
        out = json.loads(out_str)
        self.assertEqual(out["status"], "RESOLVED")
        self.assertEqual(out["selected"], {"entity_kind": "edge", "index": 0})
        self.assertEqual(out["reference_guard"]["evidence_schema"], "r9-evidence/1")


if __name__ == "__main__":
    unittest.main()
